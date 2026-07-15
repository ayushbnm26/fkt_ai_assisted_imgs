"""Bounded Playwright fallback that captures evidence without scraping broadly.

The request-first client remains the preferred product-page path.  This module
owns the more expensive browser only for cases where client-side execution may
expose additional evidence.  It deliberately returns capture artifacts rather
than deciding product identity or gallery membership; those semantic decisions
belong to :mod:`flipkart_client` and :mod:`gallery_extractor`.

One Playwright process and browser context are reused for the lifetime of the
adapter. Individual pages are bounded by a semaphore and are always closed;
unexpected context pages are scheduled for immediate closure. Fonts and
non-Flipkart/Flixcart resources are blocked, while allowed product images,
scripts, and fetch/XHR responses remain available because they can carry
gallery evidence.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import sys
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Protocol, cast
from urllib.parse import quote, urlsplit

from playwright.async_api import (
    Browser,
    BrowserContext,
    Page,
    Playwright,
    async_playwright,
)
from playwright.async_api import (
    TimeoutError as PlaywrightTimeoutError,
)

from .config import AppConfig
from .flipkart_client import normalize_fsn
from .models import ErrorCode, PageSnapshot, PipelineError, Stage, parse_retry_after

_GALLERY_EVIDENCE_SELECTOR = (
    '[data-primary-gallery="true"], [formationchildrendata][pagecontext][renderables]'
)
_JSON_MIME_RE = re.compile(r"(?:^|[;/\s])(?:application|text)/(?:[\w.-]+\+)?json(?:$|[;\s])", re.I)
_SAFE_RESPONSE_HEADERS = frozenset({"content-type", "retry-after", "x-request-id"})


@dataclass(frozen=True, slots=True)
class BrowserCapture:
    """Evidence returned by one browser navigation.

    ``snapshot.html`` is the raw main-document response body, not a serialization
    of the hydrated DOM.  The distinction matters because Flipkart currently
    removes its ``is_script`` initial-state node during hydration.
    """

    snapshot: PageSnapshot
    rendered_html: str
    network_json: tuple[Any, ...]
    elapsed_seconds: float


class _RequestLike(Protocol):
    @property
    def resource_type(self) -> str: ...

    @property
    def url(self) -> str: ...


class _ResponseLike(Protocol):
    @property
    def request(self) -> _RequestLike: ...

    @property
    def status(self) -> int: ...

    @property
    def url(self) -> str: ...

    @property
    def headers(self) -> dict[str, str]: ...

    async def body(self) -> bytes: ...


class _RouteLike(Protocol):
    @property
    def request(self) -> _RequestLike: ...

    async def abort(self, error_code: str | None = None) -> None: ...

    async def continue_(self) -> None: ...


class _PageLike(Protocol):
    @property
    def url(self) -> str: ...

    def set_default_navigation_timeout(self, timeout: float) -> None: ...

    def set_default_timeout(self, timeout: float) -> None: ...

    async def route(
        self,
        url: str,
        handler: Callable[[_RouteLike], Awaitable[None]],
    ) -> None: ...

    def on(self, event: str, handler: Callable[[_ResponseLike], object]) -> None: ...

    def remove_listener(self, event: str, handler: Callable[[_ResponseLike], object]) -> None: ...

    async def goto(
        self,
        url: str,
        *,
        wait_until: str,
        timeout: float,
    ) -> _ResponseLike | None: ...

    async def wait_for_selector(
        self,
        selector: str,
        *,
        state: str,
        timeout: float,
    ) -> object: ...

    async def content(self) -> str: ...

    async def close(self) -> None: ...


class BrowserAdapter(Protocol):
    """Small injectable boundary that keeps unit tests browser-independent."""

    async def start(self, config: AppConfig) -> None: ...

    async def new_page(self) -> _PageLike: ...

    async def close(self) -> None: ...


class PlaywrightBrowserAdapter:
    """Production adapter owning one Playwright/Chromium/context lifecycle."""

    def __init__(self) -> None:
        self._playwright: Playwright | None = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._creating_owned_page = False
        self._popup_close_tasks: set[asyncio.Task[None]] = set()
        self._cleanup_timeout_seconds = 3.0

    def _on_context_page(self, page: Page) -> None:
        """Close any top-level page not explicitly created by ``new_page``.

        Playwright emits the context ``page`` event synchronously while
        ``context.new_page`` is awaiting its result. Browser fallback is
        deliberately single-page, so this creation guard distinguishes the
        owned page from page-controlled popups without retaining every
        previously closed page object.
        """

        if self._creating_owned_page:
            return
        task = asyncio.create_task(self._close_unexpected_page(page))
        self._popup_close_tasks.add(task)
        task.add_done_callback(self._popup_close_tasks.discard)

    @staticmethod
    async def _close_unexpected_page(page: Page) -> None:
        # A popup can disappear between the context event and this task.
        # Context shutdown remains the final containment boundary.
        with suppress(Exception):
            await page.close()

    async def _drain_popup_close_tasks(self) -> None:
        tasks = tuple(self._popup_close_tasks)
        if not tasks:
            return
        try:
            await asyncio.wait_for(
                asyncio.gather(*tasks, return_exceptions=True),
                timeout=max(self._cleanup_timeout_seconds, 0.001),
            )
        except TimeoutError:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._popup_close_tasks.difference_update(tasks)

    async def start(self, config: AppConfig) -> None:
        if self._context is not None:
            return
        self._cleanup_timeout_seconds = config.cleanup_grace_seconds
        playwright = await async_playwright().start()
        browser: Browser | None = None
        try:
            browser = await playwright.chromium.launch(headless=config.headless)
            context = await browser.new_context(
                user_agent=config.user_agent,
                locale="en-US",
                viewport={"width": 1365, "height": 900},
                accept_downloads=False,
                service_workers="block",
            )
            context.on("page", self._on_context_page)
            await context.route("**/*", _route_browser_resource)
            await context.route_web_socket("**/*", lambda route: route.close(code=1008))
        except Exception:
            try:
                if browser is not None:
                    await browser.close()
            finally:
                await playwright.stop()
            raise
        self._playwright = playwright
        self._browser = browser
        self._context = context

    async def new_page(self) -> _PageLike:
        if self._context is None:
            raise RuntimeError("Playwright adapter has not been started")
        if self._creating_owned_page:
            raise RuntimeError("Concurrent Playwright page creation is not allowed")
        self._creating_owned_page = True
        try:
            return cast(_PageLike, await self._context.new_page())
        finally:
            self._creating_owned_page = False

    async def close(self) -> None:
        context, self._context = self._context, None
        browser, self._browser = self._browser, None
        playwright, self._playwright = self._playwright, None
        first_error: Exception | None = None
        await self._drain_popup_close_tasks()
        for closer in (
            context.close if context is not None else None,
            browser.close if browser is not None else None,
            playwright.stop if playwright is not None else None,
        ):
            if closer is None:
                continue
            try:
                await closer()
            except Exception as exc:  # Cleanup must continue through all owned resources.
                if first_error is None:
                    first_error = exc
        if first_error is not None:
            raise first_error


def _allowed_page_url(url: str, allowed_hosts: tuple[str, ...]) -> bool:
    """Accept only an HTTPS URL on the explicit page-host allowlist."""

    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    normalized_hosts = {item.lower().rstrip(".") for item in allowed_hosts}
    return (
        parts.scheme.lower() == "https"
        and port in (None, 443)
        and not parts.username
        and not parts.password
        and host in normalized_hosts
    )


def _allowed_browser_resource(url: str) -> bool:
    """Restrict page-controlled browser egress to evidenced Flipkart domains."""

    parts = urlsplit(url)
    host = (parts.hostname or "").lower().rstrip(".")
    if (
        parts.scheme.lower() != "https"
        or not host
        or parts.username is not None
        or parts.password is not None
        or parts.port not in (None, 443)
    ):
        return False
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return False
    return host in {"flipkart.com", "flixcart.com"} or host.endswith(
        (".flipkart.com", ".flixcart.com")
    )


async def _route_browser_resource(route: _RouteLike) -> None:
    if route.request.resource_type == "font" or not _allowed_browser_resource(route.request.url):
        await route.abort()
    else:
        await route.continue_()


def _scoped_flipkart_json_response(response: _ResponseLike) -> bool:
    """Limit JSON capture to HTTPS Flipkart fetch/XHR responses.

    Third-party telemetry and advertising payloads are untrusted and irrelevant
    to product ownership.  A Flipkart-scoped response is still merely evidence;
    the gallery extractor must prove its FSN and Product-record semantics.
    """

    if response.request.resource_type not in {"fetch", "xhr"}:
        return False
    if not 200 <= response.status < 300:
        return False
    try:
        parts = urlsplit(response.url)
        port = parts.port
    except ValueError:
        return False
    host = (parts.hostname or "").lower().rstrip(".")
    if (
        parts.scheme.lower() != "https"
        or port not in (None, 443)
        or parts.username
        or parts.password
        or not (host == "flipkart.com" or host.endswith(".flipkart.com"))
    ):
        return False
    headers = {key.lower(): value for key, value in response.headers.items()}
    content_type = headers.get("content-type", "")
    return bool(_JSON_MIME_RE.search(content_type))


async def _read_json_response(response: _ResponseLike, max_bytes: int) -> tuple[Any, int] | None:
    """Read one already-scoped response under a strict memory bound."""

    headers = {key.lower(): value for key, value in response.headers.items()}
    advertised = headers.get("content-length")
    try:
        if advertised is not None:
            advertised_bytes = int(advertised)
            if advertised_bytes < 0 or advertised_bytes > max_bytes:
                return None
    except ValueError:
        return None
    try:
        body = await response.body()
    except Exception:
        return None
    if len(body) > max_bytes:
        return None
    try:
        return json.loads(body), len(body)
    except (UnicodeDecodeError, json.JSONDecodeError):
        return None


def _decode_html(body: bytes, content_type: str) -> str:
    match = re.search(r"charset\s*=\s*([\w.-]+)", content_type, re.I)
    encoding = match.group(1) if match else "utf-8"
    try:
        return body.decode(encoding, errors="replace")
    except LookupError:
        return body.decode("utf-8", errors="replace")


def _raise_for_status(status: int, url: str, retry_after: str | None = None) -> None:
    if status == 200:
        return
    mapping: dict[int, tuple[ErrorCode, bool]] = {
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
        f"Browser navigation returned HTTP {status}",
        stage=Stage.BROWSER,
        retryable=retryable,
        http_status=status,
        url=url,
        retry_after_seconds=parse_retry_after(retry_after),
    )


class BrowserFallback:
    """Reusable, bounded capture service for Playwright fallback evidence."""

    def __init__(
        self,
        config: AppConfig,
        *,
        adapter: BrowserAdapter | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.config = config
        self._adapter = adapter or PlaywrightBrowserAdapter()
        self._clock = clock
        self._semaphore = asyncio.Semaphore(config.browser_concurrency)
        self._start_lock = asyncio.Lock()
        self._started = False
        self._closed = False

    async def __aenter__(self) -> BrowserFallback:
        # Keep the expensive optional dependency truly lazy. Request-first
        # extraction should not launch Chromium unless it actually needs the
        # browser fallback.
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def _ensure_started(self) -> None:
        if self._closed:
            raise PipelineError(
                ErrorCode.BROWSER_CRASH,
                "Browser fallback was used after it was closed",
                stage=Stage.BROWSER,
                retryable=False,
            )
        if self._started:
            return
        async with self._start_lock:
            if self._started:
                return
            try:
                await self._adapter.start(self.config)
            except PipelineError:
                raise
            except Exception as exc:
                raise PipelineError(
                    ErrorCode.BROWSER_CRASH,
                    f"Playwright could not start: {type(exc).__name__}",
                    stage=Stage.BROWSER,
                    retryable=True,
                ) from exc
            self._started = True

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._started:
            return
        try:
            await asyncio.wait_for(
                self._adapter.close(),
                timeout=max(self.config.cleanup_grace_seconds, 0.001),
            )
        except Exception as exc:
            raise PipelineError(
                ErrorCode.BROWSER_CRASH,
                f"Playwright cleanup failed: {type(exc).__name__}",
                stage=Stage.BROWSER,
                retryable=True,
            ) from exc
        finally:
            self._started = False

    async def _invalidate(self) -> None:
        """Discard a crashed context so the next retry starts a clean browser."""

        async with self._start_lock:
            if not self._started:
                return
            try:
                await asyncio.wait_for(
                    self._adapter.close(),
                    timeout=max(self.config.cleanup_grace_seconds, 0.001),
                )
            except Exception:
                pass
            finally:
                self._started = False

    async def capture(self, fsn: str) -> BrowserCapture:
        """Navigate one exact FSN and capture raw, rendered, and JSON evidence."""

        requested = normalize_fsn(fsn)
        request_url = f"https://www.flipkart.com/product/p/itme?pid={quote(requested, safe='')}"
        await self._ensure_started()
        started = self._clock()
        async with self._semaphore:
            page: _PageLike | None = None
            invalidate = False
            try:
                page = await self._adapter.new_page()
                return await self._capture_page(
                    page=page,
                    requested=requested,
                    request_url=request_url,
                    started=started,
                )
            except PipelineError as exc:
                invalidate = exc.code is ErrorCode.BROWSER_CRASH
                raise
            except PlaywrightTimeoutError as exc:
                raise PipelineError(
                    ErrorCode.PAGE_TIMEOUT,
                    "Browser operation timed out",
                    stage=Stage.BROWSER,
                    retryable=True,
                    url=request_url,
                ) from exc
            except Exception as exc:
                invalidate = True
                raise PipelineError(
                    ErrorCode.BROWSER_CRASH,
                    f"Browser operation failed: {type(exc).__name__}",
                    stage=Stage.BROWSER,
                    retryable=True,
                    url=request_url,
                ) from exc
            finally:
                cleanup_error: Exception | None = None
                primary_failure = sys.exc_info()[0] is not None
                if page is not None:
                    cleanup_error = await self._close_page(page)
                    invalidate = invalidate or cleanup_error is not None
                if invalidate:
                    await self._invalidate()
                if cleanup_error is not None and not primary_failure:
                    raise PipelineError(
                        ErrorCode.BROWSER_CRASH,
                        f"Browser page cleanup failed: {type(cleanup_error).__name__}",
                        stage=Stage.BROWSER,
                        retryable=True,
                        url=request_url,
                    ) from cleanup_error

    async def _capture_page(
        self,
        *,
        page: _PageLike,
        requested: str,
        request_url: str,
        started: float,
    ) -> BrowserCapture:
        navigation_ms = self.config.navigation_timeout_seconds * 1000
        gallery_ms = self.config.gallery_timeout_seconds * 1000
        page.set_default_navigation_timeout(navigation_ms)
        page.set_default_timeout(gallery_ms)

        await page.route("**/*", _route_browser_resource)

        records: list[tuple[int, Any]] = []
        response_tasks: set[asyncio.Task[None]] = set()
        sequence = 0
        aggregate_json_bytes = 0
        capture_overflow = False

        async def consume_json(response: _ResponseLike, response_sequence: int) -> None:
            nonlocal aggregate_json_bytes, capture_overflow
            decoded = await _read_json_response(response, self.config.max_page_bytes)
            if decoded is not None:
                value, byte_count = decoded
                if aggregate_json_bytes + byte_count > self.config.max_browser_json_bytes:
                    capture_overflow = True
                    return
                aggregate_json_bytes += byte_count
                records.append((response_sequence, value))

        def on_response(response: _ResponseLike) -> None:
            nonlocal capture_overflow, sequence
            if not _scoped_flipkart_json_response(response):
                return
            if sequence >= self.config.max_browser_json_responses:
                capture_overflow = True
                return
            response_sequence = sequence
            sequence += 1
            task = asyncio.create_task(consume_json(response, response_sequence))
            response_tasks.add(task)
            task.add_done_callback(response_tasks.discard)

        capture_succeeded = False
        page.on("response", on_response)
        try:
            try:
                main_response = await page.goto(
                    request_url,
                    wait_until="domcontentloaded",
                    timeout=navigation_ms,
                )
            except PlaywrightTimeoutError as exc:
                raise PipelineError(
                    ErrorCode.PAGE_TIMEOUT,
                    "Browser navigation timed out",
                    stage=Stage.BROWSER,
                    retryable=True,
                    url=request_url,
                ) from exc
            if main_response is None:
                raise PipelineError(
                    ErrorCode.PAGE_NOT_FOUND,
                    "Browser navigation returned no main-document response",
                    stage=Stage.BROWSER,
                    retryable=True,
                    url=request_url,
                )

            final_url = page.url or main_response.url
            if not _allowed_page_url(final_url, self.config.allowed_page_hosts):
                raise PipelineError(
                    ErrorCode.REDIRECT_OUT_OF_SCOPE,
                    "Browser navigation left the Flipkart HTTPS allowlist",
                    stage=Stage.BROWSER,
                    retryable=False,
                    url=final_url,
                )
            _raise_for_status(
                main_response.status,
                final_url,
                main_response.headers.get("retry-after"),
            )
            headers = {key.lower(): value for key, value in main_response.headers.items()}
            content_type = headers.get("content-type", "").lower()
            if "text/html" not in content_type:
                raise PipelineError(
                    ErrorCode.PAGE_NOT_FOUND,
                    f"Browser main response was not HTML ({content_type or 'missing MIME'})",
                    stage=Stage.BROWSER,
                    retryable=False,
                    http_status=main_response.status,
                    url=final_url,
                )
            advertised = headers.get("content-length")
            try:
                if advertised is not None:
                    advertised_bytes = int(advertised)
                    if advertised_bytes < 0:
                        raise PipelineError(
                            ErrorCode.PAGE_NOT_FOUND,
                            "Browser main response had a negative Content-Length",
                            stage=Stage.BROWSER,
                            retryable=False,
                            url=final_url,
                        )
                    if advertised_bytes > self.config.max_page_bytes:
                        raise PipelineError(
                            ErrorCode.PAGE_NOT_FOUND,
                            "Browser main HTML exceeded the configured byte limit",
                            stage=Stage.BROWSER,
                            retryable=False,
                            url=final_url,
                        )
            except ValueError as exc:
                raise PipelineError(
                    ErrorCode.PAGE_NOT_FOUND,
                    "Browser main response had an invalid Content-Length",
                    stage=Stage.BROWSER,
                    retryable=False,
                    url=final_url,
                ) from exc
            try:
                raw_body = await asyncio.wait_for(
                    main_response.body(),
                    timeout=self.config.navigation_timeout_seconds,
                )
            except TimeoutError as exc:
                raise PipelineError(
                    ErrorCode.PAGE_TIMEOUT,
                    "Raw browser main response timed out",
                    stage=Stage.BROWSER,
                    retryable=True,
                    url=final_url,
                ) from exc
            if len(raw_body) > self.config.max_page_bytes:
                raise PipelineError(
                    ErrorCode.PAGE_NOT_FOUND,
                    "Browser main HTML exceeded the configured byte limit",
                    stage=Stage.BROWSER,
                    retryable=False,
                    url=final_url,
                )
            raw_html = _decode_html(raw_body, content_type)
            snapshot_elapsed = self._clock() - started

            try:
                await page.wait_for_selector(
                    _GALLERY_EVIDENCE_SELECTOR,
                    state="attached",
                    timeout=gallery_ms,
                )
            except PlaywrightTimeoutError as exc:
                # A network-only product implementation may legitimately have
                # no recognized DOM boundary.  Preserve already-observed,
                # scoped JSON for the semantic extractor; without either form
                # of evidence the capture is incomplete and must be retried.
                if not records and not response_tasks:
                    raise PipelineError(
                        ErrorCode.GALLERY_NOT_FOUND,
                        "Browser timed out waiting for scoped gallery evidence",
                        stage=Stage.BROWSER,
                        retryable=True,
                        url=final_url,
                    ) from exc
            try:
                rendered_html = await asyncio.wait_for(
                    page.content(),
                    timeout=self.config.gallery_timeout_seconds,
                )
            except TimeoutError as exc:
                raise PipelineError(
                    ErrorCode.PAGE_TIMEOUT,
                    "Rendered browser HTML capture timed out",
                    stage=Stage.BROWSER,
                    retryable=True,
                    url=final_url,
                ) from exc
            if len(rendered_html.encode("utf-8")) > self.config.max_page_bytes:
                raise PipelineError(
                    ErrorCode.PARTIAL_GALLERY,
                    "Rendered browser HTML exceeded the configured byte limit",
                    stage=Stage.BROWSER,
                    retryable=False,
                    url=final_url,
                )
            capture_succeeded = True
        finally:
            page.remove_listener("response", on_response)
            if not capture_succeeded:
                for task in response_tasks:
                    task.cancel()
                if response_tasks:
                    await asyncio.gather(*tuple(response_tasks), return_exceptions=True)

        if response_tasks:
            try:
                await asyncio.wait_for(
                    asyncio.gather(*tuple(response_tasks)),
                    timeout=self.config.gallery_timeout_seconds,
                )
            except TimeoutError as exc:
                for task in response_tasks:
                    task.cancel()
                raise PipelineError(
                    ErrorCode.PAGE_TIMEOUT,
                    "Scoped browser JSON capture timed out",
                    stage=Stage.BROWSER,
                    retryable=True,
                    url=final_url,
                ) from exc
        if capture_overflow:
            raise PipelineError(
                ErrorCode.PARTIAL_GALLERY,
                "Scoped browser JSON capture exceeded its count or aggregate-byte cap",
                stage=Stage.BROWSER,
                retryable=False,
                url=final_url,
            )
        records.sort(key=lambda item: item[0])
        snapshot = PageSnapshot(
            requested_fsn=requested,
            request_url=request_url,
            final_url=final_url,
            status_code=main_response.status,
            html=raw_html,
            elapsed_seconds=snapshot_elapsed,
            response_headers={
                key: value for key, value in headers.items() if key in _SAFE_RESPONSE_HEADERS
            },
        )
        return BrowserCapture(
            snapshot=snapshot,
            rendered_html=rendered_html,
            network_json=tuple(value for _index, value in records),
            elapsed_seconds=self._clock() - started,
        )

    async def _close_page(self, page: _PageLike) -> Exception | None:
        try:
            await asyncio.wait_for(
                page.close(),
                timeout=max(self.config.cleanup_grace_seconds, 0.001),
            )
        except Exception as exc:
            # The caller preserves an existing capture failure, but a cleanup
            # failure after an otherwise successful capture is itself fatal.
            return exc
        return None


__all__ = [
    "BrowserAdapter",
    "BrowserCapture",
    "BrowserFallback",
    "PlaywrightBrowserAdapter",
]
