"""Request-first Flipkart page retrieval and active-product verification.

This module intentionally does not extract arbitrary images.  Its sole site-
specific responsibility is to retrieve a bounded HTML document and prove that
the document describes the requested active FSN using page-level evidence.
"""

from __future__ import annotations

import asyncio
import json
import re
import time
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlsplit

import httpx

from .config import AppConfig
from .models import (
    ErrorCode,
    IdentityEvidence,
    PageSnapshot,
    PipelineError,
    Stage,
    VerifiedProductPage,
    parse_retry_after,
)

FSN_PATTERN = re.compile(r"^[A-Z0-9]{5,64}$")
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}


@dataclass(frozen=True, slots=True)
class ScriptNode:
    attributes: dict[str, str]
    text: str


@dataclass(frozen=True, slots=True)
class ParsedDocument:
    scripts: tuple[ScriptNode, ...]
    metas: tuple[dict[str, str], ...]
    links: tuple[dict[str, str], ...]
    title: str

    def meta_content(self, key: str) -> tuple[str, ...]:
        wanted = key.lower()
        return tuple(
            attrs.get("content", "")
            for attrs in self.metas
            if attrs.get("property", "").lower() == wanted
            or attrs.get("name", "").lower() == wanted
        )

    @property
    def canonical_url(self) -> str | None:
        for attrs in self.links:
            if "canonical" in attrs.get("rel", "").lower().split():
                return attrs.get("href") or None
        return None


class _EvidenceHTMLParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.scripts: list[ScriptNode] = []
        self.metas: list[dict[str, str]] = []
        self.links: list[dict[str, str]] = []
        self._script_attrs: dict[str, str] | None = None
        self._script_text: list[str] = []
        self._in_title = False
        self._title: list[str] = []

    @staticmethod
    def _attrs(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
        return {key.lower(): value or "" for key, value in attrs}

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        normalized = tag.lower()
        values = self._attrs(attrs)
        if normalized == "script":
            self._script_attrs = values
            self._script_text = []
        elif normalized == "meta":
            self.metas.append(values)
        elif normalized == "link":
            self.links.append(values)
        elif normalized == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        normalized = tag.lower()
        if normalized == "script" and self._script_attrs is not None:
            self.scripts.append(ScriptNode(self._script_attrs, "".join(self._script_text)))
            self._script_attrs = None
            self._script_text = []
        elif normalized == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        if self._script_attrs is not None:
            self._script_text.append(data)
        if self._in_title:
            self._title.append(data)

    def document(self) -> ParsedDocument:
        return ParsedDocument(
            scripts=tuple(self.scripts),
            metas=tuple(self.metas),
            links=tuple(self.links),
            title="".join(self._title).strip(),
        )


def parse_document(html: str) -> ParsedDocument:
    parser = _EvidenceHTMLParser()
    try:
        parser.feed(html)
        parser.close()
    except Exception as exc:  # HTMLParser can surface malformed entity/parser failures.
        raise PipelineError(
            ErrorCode.GALLERY_AMBIGUOUS,
            f"Page HTML could not be parsed: {type(exc).__name__}",
            stage=Stage.IDENTITY,
            retryable=False,
        ) from exc
    return parser.document()


def normalize_fsn(value: str) -> str:
    normalized = value.strip().upper()
    if not FSN_PATTERN.fullmatch(normalized):
        raise PipelineError(
            ErrorCode.INVALID_FSN,
            "FSN must contain 5-64 ASCII letters or digits",
            stage=Stage.INPUT,
            retryable=False,
        )
    return normalized


def pid_from_url(url: str) -> str | None:
    try:
        values = parse_qs(urlsplit(url).query).get("pid", [])
    except ValueError:
        return None
    if not values:
        return None
    candidate = values[0].strip().upper()
    return candidate if FSN_PATTERN.fullmatch(candidate) else None


def iter_json_ld(document: ParsedDocument) -> tuple[Any, ...]:
    values: list[Any] = []
    for script in document.scripts:
        if script.attributes.get("type", "").lower() != "application/ld+json":
            continue
        try:
            parsed = json.loads(script.text)
        except (json.JSONDecodeError, TypeError):
            continue
        if isinstance(parsed, list):
            values.extend(parsed)
        else:
            values.append(parsed)
    return tuple(values)


def initial_state(document: ParsedDocument) -> dict[str, Any] | None:
    """Parse only the observed ``is_script`` assignment; never evaluate JS."""

    prefix = "window.__INITIAL_STATE__ ="
    for script in document.scripts:
        if script.attributes.get("id") != "is_script":
            continue
        text = script.text.strip()
        if not text.startswith(prefix):
            return None
        payload = text[len(prefix) :].strip()
        if payload.endswith(";"):
            payload = payload[:-1].rstrip()
        try:
            value = json.loads(payload)
        except json.JSONDecodeError:
            return None
        return value if isinstance(value, dict) else None
    return None


def _state_page_fsn(state: dict[str, Any] | None) -> str | None:
    if state is None:
        return None
    try:
        value = state["multiWidgetState"]["pageMeta"]["productId"]
    except (KeyError, TypeError):
        return None
    if isinstance(value, str) and FSN_PATTERN.fullmatch(value.strip().upper()):
        return value.strip().upper()
    return None


def _state_identity_values(state: dict[str, Any] | None) -> tuple[IdentityEvidence, ...]:
    if state is None:
        return ()
    candidates = (
        ("initial_state.pageMeta.productId", ("multiWidgetState", "pageMeta", "productId")),
        (
            "initial_state.pageMeta.pageUriQueryParams.pid",
            ("multiWidgetState", "pageMeta", "pageUriQueryParams", "pid"),
        ),
        (
            "initial_state.pageDataResponse.pageContext.productId",
            ("multiWidgetState", "pageDataResponse", "pageContext", "productId"),
        ),
    )
    evidence: list[IdentityEvidence] = []
    for source, path in candidates:
        value: Any = state
        try:
            for key in path:
                value = value[key]
        except (KeyError, TypeError):
            continue
        if isinstance(value, str) and FSN_PATTERN.fullmatch(value.strip().upper()):
            evidence.append(IdentityEvidence(source, value.strip().upper()))
    return tuple(evidence)


def _product_skus(document: ParsedDocument) -> tuple[str, ...]:
    found: list[str] = []
    for value in iter_json_ld(document):
        if not isinstance(value, dict):
            continue
        value_type = value.get("@type")
        if value_type != "Product":
            continue
        sku = value.get("sku")
        if isinstance(sku, str) and FSN_PATTERN.fullmatch(sku.strip().upper()):
            found.append(sku.strip().upper())
    return tuple(found)


def detect_block_page(document: ParsedDocument, html: str) -> ErrorCode | None:
    """Detect explicit block UI without matching config words inside large state.

    The current legitimate product HTML itself contains generic words such as
    ``captcha`` in configuration data, so broad substring tests would create
    false block classifications.
    """

    title = document.title.lower()
    prefix = html[:200_000].lower()
    if "captcha" in title or "verify you are human" in title:
        return ErrorCode.CAPTCHA_DETECTED
    explicit_captcha = (
        'id="captcha"' in prefix
        or "id='captcha'" in prefix
        or 'name="captcha"' in prefix
        or "name='captcha'" in prefix
        or "please verify you are a human" in prefix
    )
    if explicit_captcha:
        return ErrorCode.CAPTCHA_DETECTED
    if any(
        marker in title for marker in ("access denied", "request blocked", "temporarily blocked")
    ):
        return ErrorCode.ANTI_BOT_PAGE
    return None


def verify_product_identity(snapshot: PageSnapshot) -> VerifiedProductPage:
    """Require content-level identity and reject any authoritative conflict."""

    requested = normalize_fsn(snapshot.requested_fsn)
    document = parse_document(snapshot.html)
    block = detect_block_page(document, snapshot.html)
    if block is not None:
        raise PipelineError(
            block,
            "Flipkart returned an explicit verification or block page",
            stage=Stage.IDENTITY,
            retryable=True,
            http_status=snapshot.status_code,
            url=snapshot.final_url,
        )

    evidence: list[IdentityEvidence] = []
    final_pid = pid_from_url(snapshot.final_url)
    if final_pid:
        evidence.append(IdentityEvidence("final_url.pid", final_pid))
    if document.canonical_url:
        canonical_pid = pid_from_url(document.canonical_url)
        if canonical_pid:
            evidence.append(IdentityEvidence("canonical.pid", canonical_pid))
    for value in document.meta_content("og:url"):
        if meta_pid := pid_from_url(value):
            evidence.append(IdentityEvidence("meta.og:url.pid", meta_pid))
    for value in document.meta_content("al:android:url"):
        if meta_pid := pid_from_url(value):
            evidence.append(IdentityEvidence("meta.al:android:url.pid", meta_pid))
    evidence.extend(_state_identity_values(initial_state(document)))
    for index, sku in enumerate(_product_skus(document)):
        evidence.append(IdentityEvidence(f"jsonld.product[{index}].sku", sku))

    mismatches = [item for item in evidence if item.observed_fsn != requested]
    if mismatches:
        sources = ", ".join(f"{item.source}={item.observed_fsn}" for item in mismatches)
        raise PipelineError(
            ErrorCode.PRODUCT_ID_MISMATCH,
            f"Authoritative product identity conflicts with requested FSN ({sources})",
            stage=Stage.IDENTITY,
            retryable=False,
            url=snapshot.final_url,
        )
    content_sources = {
        item.source
        for item in evidence
        if item.source.startswith(("initial_state", "jsonld", "meta.og"))
    }
    if not evidence or not content_sources:
        raise PipelineError(
            ErrorCode.PRODUCT_IDENTITY_MISSING,
            "No authoritative content-level active product identifier was found",
            stage=Stage.IDENTITY,
            retryable=True,
            url=snapshot.final_url,
        )
    return VerifiedProductPage(
        snapshot=snapshot,
        active_fsn=requested,
        canonical_url=document.canonical_url,
        evidence=tuple(evidence),
    )


def _allowed_page_url(url: str, hosts: tuple[str, ...]) -> bool:
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    return (
        parts.scheme.lower() == "https"
        and port in (None, 443)
        and not parts.username
        and not parts.password
        and host in {item.lower().rstrip(".") for item in hosts}
    )


class FlipkartClient:
    """Reusable request-first client with bounded concurrency and redirects."""

    def __init__(self, config: AppConfig, *, client: httpx.AsyncClient | None = None) -> None:
        self.config = config
        self._owned_client = client is None
        timeout = httpx.Timeout(
            connect=config.connect_timeout_seconds,
            read=config.read_timeout_seconds,
            write=config.read_timeout_seconds,
            pool=config.connect_timeout_seconds,
        )
        self._client = client or httpx.AsyncClient(
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
            headers={
                "User-Agent": config.user_agent,
                "Accept": "text/html,application/xhtml+xml",
                "Accept-Language": "en-US,en;q=0.9",
            },
            limits=httpx.Limits(
                max_connections=config.page_concurrency,
                max_keepalive_connections=config.page_concurrency,
            ),
        )
        self._semaphore = asyncio.Semaphore(config.page_concurrency)

    async def __aenter__(self) -> FlipkartClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._owned_client:
            await self._client.aclose()

    async def fetch(self, fsn: str) -> PageSnapshot:
        requested = normalize_fsn(fsn)
        url = f"https://www.flipkart.com/product/p/itme?pid={quote(requested, safe='')}"
        started = time.monotonic()
        async with self._semaphore:
            try:
                current = url
                for _redirect in range(6):
                    if not _allowed_page_url(current, self.config.allowed_page_hosts):
                        raise PipelineError(
                            ErrorCode.REDIRECT_OUT_OF_SCOPE,
                            "Product page redirect left the Flipkart HTTPS allowlist",
                            stage=Stage.PAGE_FETCH,
                            retryable=False,
                            url=current,
                        )
                    async with self._client.stream("GET", current) as response:
                        if response.status_code in _REDIRECT_STATUSES:
                            location = response.headers.get("location")
                            if not location:
                                raise PipelineError(
                                    ErrorCode.REDIRECT_OUT_OF_SCOPE,
                                    "Product redirect omitted Location",
                                    stage=Stage.PAGE_FETCH,
                                    retryable=False,
                                    http_status=response.status_code,
                                    url=current,
                                )
                            current = urljoin(current, location)
                            continue
                        self._raise_for_status(
                            response.status_code,
                            current,
                            response.headers.get("retry-after"),
                        )
                        content_type = response.headers.get("content-type", "").lower()
                        if "text/html" not in content_type:
                            raise PipelineError(
                                ErrorCode.PAGE_NOT_FOUND,
                                f"Product response was not HTML ({content_type or 'missing MIME'})",
                                stage=Stage.PAGE_FETCH,
                                retryable=False,
                                http_status=response.status_code,
                                url=current,
                            )
                        advertised = response.headers.get("content-length")
                        if advertised:
                            try:
                                advertised_bytes = int(advertised)
                            except ValueError as exc:
                                raise PipelineError(
                                    ErrorCode.PAGE_NOT_FOUND,
                                    "Product HTML contained a malformed Content-Length",
                                    stage=Stage.PAGE_FETCH,
                                    retryable=False,
                                    url=current,
                                ) from exc
                            if advertised_bytes < 0:
                                raise PipelineError(
                                    ErrorCode.PAGE_NOT_FOUND,
                                    "Product HTML contained a negative Content-Length",
                                    stage=Stage.PAGE_FETCH,
                                    retryable=False,
                                    url=current,
                                )
                            if advertised_bytes > self.config.max_page_bytes:
                                raise PipelineError(
                                    ErrorCode.PAGE_NOT_FOUND,
                                    "Product HTML exceeded the configured byte limit",
                                    stage=Stage.PAGE_FETCH,
                                    retryable=False,
                                    url=current,
                                )
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > self.config.max_page_bytes:
                                raise PipelineError(
                                    ErrorCode.PAGE_NOT_FOUND,
                                    "Product HTML exceeded the configured byte limit",
                                    stage=Stage.PAGE_FETCH,
                                    retryable=False,
                                    url=current,
                                )
                        html = bytes(body).decode(response.encoding or "utf-8", errors="replace")
                        return PageSnapshot(
                            requested_fsn=requested,
                            request_url=url,
                            final_url=str(response.url),
                            status_code=response.status_code,
                            html=html,
                            elapsed_seconds=time.monotonic() - started,
                            response_headers={
                                key: value
                                for key, value in response.headers.items()
                                if key.lower() in {"content-type", "retry-after", "x-request-id"}
                            },
                        )
                raise PipelineError(
                    ErrorCode.REDIRECT_OUT_OF_SCOPE,
                    "Product page exceeded the redirect limit",
                    stage=Stage.PAGE_FETCH,
                    retryable=False,
                    url=current,
                )
            except httpx.TimeoutException as exc:
                raise PipelineError(
                    ErrorCode.PAGE_TIMEOUT,
                    "Product page request timed out",
                    stage=Stage.PAGE_FETCH,
                    retryable=True,
                    url=url,
                ) from exc
            except httpx.HTTPError as exc:
                raise PipelineError(
                    ErrorCode.PAGE_TIMEOUT,
                    f"Product page transport failed: {type(exc).__name__}",
                    stage=Stage.PAGE_FETCH,
                    retryable=True,
                    url=url,
                ) from exc

    @staticmethod
    def _raise_for_status(status: int, url: str, retry_after: str | None = None) -> None:
        if status == 200:
            return
        mapping = {
            403: (ErrorCode.HTTP_403, True),
            404: (ErrorCode.PAGE_NOT_FOUND, False),
            429: (ErrorCode.HTTP_429, True),
        }
        if status in mapping:
            code, retryable = mapping[status]
        elif status >= 500:
            code, retryable = ErrorCode.HTTP_5XX, True
        else:
            code, retryable = ErrorCode.PAGE_NOT_FOUND, False
        raise PipelineError(
            code,
            f"Product page returned HTTP {status}",
            stage=Stage.PAGE_FETCH,
            retryable=retryable,
            http_status=status,
            url=url,
            retry_after_seconds=parse_retry_after(retry_after),
        )
