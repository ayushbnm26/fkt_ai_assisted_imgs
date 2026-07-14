from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from flipkart_ai_assisted.config import AppConfig
from flipkart_ai_assisted.flipkart_client import (
    FlipkartClient,
    initial_state,
    iter_json_ld,
    normalize_fsn,
    parse_document,
    pid_from_url,
    verify_product_identity,
)
from flipkart_ai_assisted.models import ErrorCode, PageSnapshot, PipelineError, Stage

FSN = "MATEFGWNWFGUHRX2"
OTHER_FSN = "CHILD12345ABCDE"
FIXTURE = Path(__file__).parent / "fixtures" / "flipkart_product_gallery.html"


def fixture_html() -> str:
    return FIXTURE.read_text(encoding="utf-8")


def snapshot(
    html: str | None = None,
    *,
    requested_fsn: str = FSN,
    final_url: str | None = None,
) -> PageSnapshot:
    return PageSnapshot(
        requested_fsn=requested_fsn,
        request_url=f"https://www.flipkart.com/product/p/itme?pid={requested_fsn}",
        final_url=final_url
        or f"https://www.flipkart.com/sanitized/p/itmfixture?pid={requested_fsn}",
        status_code=200,
        html=fixture_html() if html is None else html,
        elapsed_seconds=0.01,
        response_headers={"content-type": "text/html"},
    )


def test_fixture_parses_observed_state_and_product_jsonld() -> None:
    document = parse_document(fixture_html())
    state = initial_state(document)

    assert state is not None
    assert state["multiWidgetState"]["pageMeta"]["productId"] == FSN
    assert document.canonical_url == (
        "https://www.flipkart.com/sanitized-atlas-product/p/itmfixture?pid=" + FSN
    )
    assert [value["sku"] for value in iter_json_ld(document)] == [FSN]


def test_identity_match_requires_and_records_content_evidence() -> None:
    page = verify_product_identity(snapshot())
    evidence = {(item.source, item.observed_fsn) for item in page.evidence}

    assert page.active_fsn == FSN
    assert page.canonical_url is not None
    assert ("final_url.pid", FSN) in evidence
    assert ("canonical.pid", FSN) in evidence
    assert ("meta.og:url.pid", FSN) in evidence
    assert ("initial_state.pageMeta.productId", FSN) in evidence
    assert ("initial_state.pageMeta.pageUriQueryParams.pid", FSN) in evidence
    assert ("initial_state.pageDataResponse.pageContext.productId", FSN) in evidence
    assert ("jsonld.product[0].sku", FSN) in evidence


def test_identity_rejects_requested_fsn_mismatch() -> None:
    with pytest.raises(PipelineError) as raised:
        verify_product_identity(snapshot(requested_fsn=OTHER_FSN))

    assert raised.value.code is ErrorCode.PRODUCT_ID_MISMATCH
    assert raised.value.stage is Stage.IDENTITY
    assert not raised.value.retryable


def test_identity_rejects_one_conflicting_redirect_url_even_when_content_matches() -> None:
    redirected = snapshot(final_url=f"https://www.flipkart.com/other/p/itmredirect?pid={OTHER_FSN}")

    with pytest.raises(PipelineError, match=r"final_url\.pid") as raised:
        verify_product_identity(redirected)

    assert raised.value.code is ErrorCode.PRODUCT_ID_MISMATCH


def test_identity_can_use_content_when_final_url_has_no_pid() -> None:
    page = verify_product_identity(
        snapshot(final_url="https://www.flipkart.com/sanitized-atlas-product/p/itmfixture")
    )

    assert page.active_fsn == FSN
    assert all(item.source != "final_url.pid" for item in page.evidence)


def test_final_url_pid_without_content_metadata_is_insufficient() -> None:
    html = "<!doctype html><html><head><title>ordinary page</title></head><body></body></html>"

    with pytest.raises(PipelineError, match="content-level") as raised:
        verify_product_identity(snapshot(html))

    assert raised.value.code is ErrorCode.PRODUCT_IDENTITY_MISSING
    assert raised.value.retryable


def test_malformed_embedded_json_is_not_evaluated_or_treated_as_identity() -> None:
    html = """<!doctype html><html><head><title>ordinary page</title>
    <script id="is_script">window.__INITIAL_STATE__ = {not-valid-json};</script>
    <script type="application/ld+json">{"@type":"Product",broken}</script>
    </head><body></body></html>"""
    document = parse_document(html)

    assert initial_state(document) is None
    assert iter_json_ld(document) == ()
    with pytest.raises(PipelineError) as raised:
        verify_product_identity(snapshot(html))
    assert raised.value.code is ErrorCode.PRODUCT_IDENTITY_MISSING


def test_malformed_initial_state_can_fall_back_to_matching_jsonld_identity() -> None:
    html = f"""<!doctype html><html><head><title>ordinary page</title>
    <script id="is_script">window.__INITIAL_STATE__ = {{broken}};</script>
    <script type="application/ld+json">
      {{"@context":"https://schema.org","@type":"Product","sku":"{FSN}"}}
    </script></head><body></body></html>"""

    page = verify_product_identity(snapshot(html))

    assert [(item.source, item.observed_fsn) for item in page.evidence] == [
        ("final_url.pid", FSN),
        ("jsonld.product[0].sku", FSN),
    ]


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<html><title>Verify you are human</title></html>", ErrorCode.CAPTCHA_DETECTED),
        ("<html><title>Captcha challenge</title></html>", ErrorCode.CAPTCHA_DETECTED),
        ("<html><title>Access Denied</title></html>", ErrorCode.ANTI_BOT_PAGE),
        ("<html><title>Request blocked</title></html>", ErrorCode.ANTI_BOT_PAGE),
        ("<html><title>Ordinary</title><input name='captcha'></html>", ErrorCode.CAPTCHA_DETECTED),
    ],
)
def test_explicit_antibot_pages_are_retryable_identity_failures(
    html: str, expected: ErrorCode
) -> None:
    with pytest.raises(PipelineError) as raised:
        verify_product_identity(snapshot(html))

    assert raised.value.code is expected
    assert raised.value.stage is Stage.IDENTITY
    assert raised.value.retryable


def test_generic_captcha_word_inside_legitimate_state_is_not_a_false_positive() -> None:
    html = fixture_html().replace(
        '"sanitizedDistractors": {',
        '"configurationText": "captcha provider enabled", "sanitizedDistractors": {',
    )

    assert verify_product_identity(snapshot(html)).active_fsn == FSN


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" matefgwnwfguhrx2 ", FSN),
        ("ABCDE", "ABCDE"),
    ],
)
def test_normalize_fsn(raw: str, expected: str) -> None:
    assert normalize_fsn(raw) == expected


@pytest.mark.parametrize("raw", ["", "ABCD", "HAS-HYPHEN", "contains space", "éABCDE"])
def test_normalize_fsn_rejects_invalid_values(raw: str) -> None:
    with pytest.raises(PipelineError) as raised:
        normalize_fsn(raw)
    assert raised.value.code is ErrorCode.INVALID_FSN


def test_pid_from_url_is_case_normalized_and_strict() -> None:
    assert pid_from_url(f"https://www.flipkart.com/p?pid={FSN.lower()}&x=1") == FSN
    assert pid_from_url("https://www.flipkart.com/p?x=1") is None
    assert pid_from_url("https://www.flipkart.com/p?pid=bad-value") is None


@pytest.mark.asyncio
async def test_fetch_follows_allowlisted_relative_redirect_and_exposes_url_evidence() -> None:
    seen: list[str] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        if len(seen) == 1:
            return httpx.Response(
                302,
                headers={"location": f"/sanitized/p/itmfixture?pid={FSN}"},
                request=request,
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/html; charset=utf-8", "x-request-id": "fixture-1"},
            text=fixture_html(),
            request=request,
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await FlipkartClient(AppConfig(), client=http).fetch(FSN.lower())
    finally:
        await http.aclose()

    assert len(seen) == 2
    assert result.requested_fsn == FSN
    assert result.final_url.endswith(f"pid={FSN}")
    assert result.response_headers["x-request-id"] == "fixture-1"
    evidence = verify_product_identity(result).evidence
    assert any(item.source == "final_url.pid" and item.observed_fsn == FSN for item in evidence)


@pytest.mark.asyncio
async def test_fetch_redirect_to_different_pid_is_caught_by_identity_verification() -> None:
    call_count = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return httpx.Response(
                302,
                headers={"location": f"/other/p/itmredirect?pid={OTHER_FSN}"},
                request=request,
            )
        return httpx.Response(
            200,
            headers={"content-type": "text/html"},
            text=fixture_html(),
            request=request,
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        result = await FlipkartClient(AppConfig(), client=http).fetch(FSN)
    finally:
        await http.aclose()

    with pytest.raises(PipelineError) as raised:
        verify_product_identity(result)
    assert raised.value.code is ErrorCode.PRODUCT_ID_MISMATCH


@pytest.mark.asyncio
async def test_fetch_rejects_redirect_outside_https_host_allowlist() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"location": "https://attacker.invalid/product"}, request=request
        )

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(PipelineError) as raised:
            await FlipkartClient(AppConfig(), client=http).fetch(FSN)
    finally:
        await http.aclose()

    assert raised.value.code is ErrorCode.REDIRECT_OUT_OF_SCOPE
    assert raised.value.stage is Stage.PAGE_FETCH
    assert not raised.value.retryable


@pytest.mark.parametrize(
    ("status", "expected", "retryable"),
    [
        (403, ErrorCode.HTTP_403, True),
        (404, ErrorCode.PAGE_NOT_FOUND, False),
        (429, ErrorCode.HTTP_429, True),
        (503, ErrorCode.HTTP_5XX, True),
    ],
)
@pytest.mark.asyncio
async def test_fetch_maps_http_failures(status: int, expected: ErrorCode, retryable: bool) -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(PipelineError) as raised:
            await FlipkartClient(AppConfig(), client=http).fetch(FSN)
    finally:
        await http.aclose()

    assert raised.value.code is expected
    assert raised.value.http_status == status
    assert raised.value.retryable is retryable


@pytest.mark.asyncio
async def test_fetch_preserves_retry_after_for_pipeline_backoff() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "11"}, request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(PipelineError) as raised:
            await FlipkartClient(AppConfig(), client=http).fetch(FSN)
    finally:
        await http.aclose()

    assert raised.value.retry_after_seconds == 11.0


@pytest.mark.asyncio
async def test_fetch_rejects_non_html_and_oversized_html() -> None:
    responses = [
        (AppConfig(), {"content-type": "application/json"}, b"{}"),
        (
            AppConfig(max_page_bytes=10),
            {"content-type": "text/html", "content-length": "11"},
            b"ignored",
        ),
        (AppConfig(max_page_bytes=10), {"content-type": "text/html"}, b"x" * 11),
    ]
    for config, headers, body in responses:

        async def handler(
            request: httpx.Request,
            *,
            response_headers: dict[str, str] = headers,
            response_body: bytes = body,
        ) -> httpx.Response:
            return httpx.Response(
                200, headers=response_headers, content=response_body, request=request
            )

        http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(PipelineError) as raised:
                await FlipkartClient(config, client=http).fetch(FSN)
        finally:
            await http.aclose()
        assert raised.value.code is ErrorCode.PAGE_NOT_FOUND


@pytest.mark.asyncio
async def test_fetch_transport_timeout_is_retryable() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("fixture timeout", request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(PipelineError) as raised:
            await FlipkartClient(AppConfig(), client=http).fetch(FSN)
    finally:
        await http.aclose()

    assert raised.value.code is ErrorCode.PAGE_TIMEOUT
    assert raised.value.retryable


@pytest.mark.asyncio
async def test_fetch_stops_after_bounded_redirect_chain() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "/still-redirecting"}, request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(PipelineError) as raised:
            await FlipkartClient(AppConfig(), client=http).fetch(FSN)
    finally:
        await http.aclose()

    assert raised.value.code is ErrorCode.REDIRECT_OUT_OF_SCOPE
