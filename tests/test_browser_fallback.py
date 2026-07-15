from __future__ import annotations

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import cast

import pytest
from playwright.async_api import BrowserContext, Page
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from flipkart_ai_assisted.browser_fallback import (
    BrowserCapture,
    BrowserFallback,
    PlaywrightBrowserAdapter,
)
from flipkart_ai_assisted.config import AppConfig
from flipkart_ai_assisted.models import ErrorCode, PipelineError, Stage

FSN = "MATEFGWNWFGUHRX2"
PRODUCT_URL = f"https://www.flipkart.com/product/p/itme?pid={FSN}"


@dataclass(slots=True)
class FakeRequest:
    resource_type: str
    url: str = PRODUCT_URL


class FakeResponse:
    def __init__(
        self,
        *,
        url: str,
        body: bytes,
        status: int = 200,
        content_type: str = "application/json",
        resource_type: str = "fetch",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.url = url
        self.status = status
        self.request = FakeRequest(resource_type)
        self.headers = {"content-type": content_type, **(extra_headers or {})}
        self._body = body

    async def body(self) -> bytes:
        return self._body


class FakeRoute:
    def __init__(self, resource_type: str, url: str = PRODUCT_URL) -> None:
        self.request = FakeRequest(resource_type, url)
        self.aborted = False
        self.continued = False

    async def abort(self, error_code: str | None = None) -> None:
        del error_code
        self.aborted = True

    async def continue_(self) -> None:
        self.continued = True


class FakePage:
    def __init__(
        self,
        main_response: FakeResponse,
        *,
        rendered_html: str = "<html><body>rendered</body></html>",
        network_responses: tuple[FakeResponse, ...] = (),
        goto_error: Exception | None = None,
        wait_error: Exception | None = None,
        content_gate: asyncio.Event | None = None,
        close_error: Exception | None = None,
    ) -> None:
        self.main_response = main_response
        self.rendered_html = rendered_html
        self.network_responses = network_responses
        self.goto_error = goto_error
        self.wait_error = wait_error
        self.content_gate = content_gate
        self.close_error = close_error
        self.url = main_response.url
        self.navigation_timeout: float | None = None
        self.default_timeout: float | None = None
        self.goto_arguments: tuple[str, str, float] | None = None
        self.wait_arguments: tuple[str, str, float] | None = None
        self.route_handler: Callable[[FakeRoute], Awaitable[None]] | None = None
        self._response_handlers: list[Callable[[FakeResponse], object]] = []
        self.close_calls = 0

    def set_default_navigation_timeout(self, timeout: float) -> None:
        self.navigation_timeout = timeout

    def set_default_timeout(self, timeout: float) -> None:
        self.default_timeout = timeout

    async def route(
        self,
        url: str,
        handler: Callable[[FakeRoute], Awaitable[None]],
    ) -> None:
        assert url == "**/*"
        self.route_handler = handler

    def on(self, event: str, handler: Callable[[FakeResponse], object]) -> None:
        assert event == "response"
        self._response_handlers.append(handler)

    def remove_listener(self, event: str, handler: Callable[[FakeResponse], object]) -> None:
        assert event == "response"
        self._response_handlers.remove(handler)

    async def goto(
        self,
        url: str,
        *,
        wait_until: str,
        timeout: float,
    ) -> FakeResponse | None:
        self.goto_arguments = (url, wait_until, timeout)
        if self.goto_error is not None:
            raise self.goto_error
        for response in (self.main_response, *self.network_responses):
            for handler in tuple(self._response_handlers):
                handler(response)
        await asyncio.sleep(0)
        return self.main_response

    async def wait_for_selector(
        self,
        selector: str,
        *,
        state: str,
        timeout: float,
    ) -> object:
        self.wait_arguments = (selector, state, timeout)
        if self.wait_error is not None:
            raise self.wait_error
        return object()

    async def content(self) -> str:
        if self.content_gate is not None:
            await self.content_gate.wait()
        return self.rendered_html

    async def close(self) -> None:
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


class FakeAdapter:
    def __init__(self, pages: list[FakePage], *, start_error: Exception | None = None) -> None:
        self.pages = pages
        self.start_error = start_error
        self.start_calls = 0
        self.new_page_calls = 0
        self.close_calls = 0
        self.started_config: AppConfig | None = None

    async def start(self, config: AppConfig) -> None:
        self.start_calls += 1
        self.started_config = config
        if self.start_error is not None:
            raise self.start_error

    async def new_page(self) -> FakePage:
        page = self.pages[self.new_page_calls]
        self.new_page_calls += 1
        return page

    async def close(self) -> None:
        self.close_calls += 1


class FakeContextPage:
    def __init__(self) -> None:
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1


class FakeBrowserContext:
    def __init__(self, owned_page: FakeContextPage) -> None:
        self.owned_page = owned_page
        self.page_handler: Callable[[Page], None] | None = None
        self.close_calls = 0

    def on(self, event: str, handler: Callable[[Page], None]) -> None:
        assert event == "page"
        self.page_handler = handler

    async def new_page(self) -> Page:
        assert self.page_handler is not None
        page = cast(Page, self.owned_page)
        self.page_handler(page)
        await asyncio.sleep(0)
        return page

    def emit_popup(self, popup: FakeContextPage) -> None:
        assert self.page_handler is not None
        self.page_handler(cast(Page, popup))

    async def close(self) -> None:
        self.close_calls += 1


class StepClock:
    def __init__(self, *values: float) -> None:
        self._values = iter(values)

    def __call__(self) -> float:
        return next(self._values)


def html_response(
    *,
    status: int = 200,
    url: str = PRODUCT_URL,
    body: bytes | None = None,
    extra_headers: dict[str, str] | None = None,
) -> FakeResponse:
    raw = body or b'<html><script id="is_script">raw initial state</script></html>'
    return FakeResponse(
        url=url,
        body=raw,
        status=status,
        content_type="text/html; charset=utf-8",
        resource_type="document",
        extra_headers=extra_headers,
    )


def test_capture_preserves_raw_response_and_scopes_network_json() -> None:
    async def scenario() -> tuple[BrowserCapture, FakeAdapter, FakePage]:
        product_record = {"@type": "Product", "sku": FSN, "image": ["https://image"]}
        valid = FakeResponse(
            url="https://1.api.flipkart.com/product-data",
            body=json.dumps(product_record).encode(),
            content_type="application/json; charset=utf-8",
        )
        valid_xhr = FakeResponse(
            url="https://www.flipkart.com/product-fragment",
            body=b'{"sequence":2}',
            content_type="application/problem+json",
            resource_type="xhr",
        )
        third_party = FakeResponse(
            url="https://analytics.example.com/product-data",
            body=b'{"must_not":"appear"}',
        )
        non_json = FakeResponse(
            url="https://www.flipkart.com/not-json",
            body=b"not json",
            content_type="text/plain",
        )
        image = FakeResponse(
            url="https://www.flipkart.com/image-json",
            body=b'{"must_not":"appear"}',
            resource_type="image",
        )
        main = html_response(
            extra_headers={
                "X-Request-ID": "request-1",
                "Set-Cookie": "secret=must-not-be-captured",
            }
        )
        page = FakePage(
            main,
            rendered_html="<html><body>hydrated without is_script</body></html>",
            network_responses=(valid, third_party, valid_xhr, non_json, image),
        )
        adapter = FakeAdapter([page])
        fallback = BrowserFallback(
            AppConfig(),
            adapter=adapter,
            clock=StepClock(10.0, 10.5, 11.25),
        )
        async with fallback:
            capture = await fallback.capture(f"  {FSN.lower()}  ")
            assert page.route_handler is not None
            font_route = FakeRoute("font")
            image_route = FakeRoute("image")
            private_route = FakeRoute("fetch", "http://127.0.0.1/internal")
            external_route = FakeRoute("script", "https://evil.example/script.js")
            await page.route_handler(font_route)
            await page.route_handler(image_route)
            await page.route_handler(private_route)
            await page.route_handler(external_route)
            assert font_route.aborted and not font_route.continued
            assert image_route.continued and not image_route.aborted
            assert private_route.aborted and not private_route.continued
            assert external_route.aborted and not external_route.continued
        return capture, adapter, page

    capture, adapter, page = asyncio.run(scenario())
    assert capture.snapshot.requested_fsn == FSN
    assert capture.snapshot.request_url == PRODUCT_URL
    assert capture.snapshot.final_url == PRODUCT_URL
    assert capture.snapshot.status_code == 200
    assert "raw initial state" in capture.snapshot.html
    assert capture.rendered_html == "<html><body>hydrated without is_script</body></html>"
    assert capture.network_json == (
        {"@type": "Product", "sku": FSN, "image": ["https://image"]},
        {"sequence": 2},
    )
    assert capture.snapshot.elapsed_seconds == 0.5
    assert capture.elapsed_seconds == 1.25
    assert capture.snapshot.response_headers == {
        "content-type": "text/html; charset=utf-8",
        "x-request-id": "request-1",
    }
    assert page.navigation_timeout == AppConfig().navigation_timeout_seconds * 1000
    assert page.default_timeout == AppConfig().gallery_timeout_seconds * 1000
    assert page.goto_arguments == (
        PRODUCT_URL,
        "domcontentloaded",
        AppConfig().navigation_timeout_seconds * 1000,
    )
    assert page.wait_arguments is not None
    assert "formationchildrendata" in page.wait_arguments[0]
    assert page.wait_arguments[1:] == (
        "attached",
        AppConfig().gallery_timeout_seconds * 1000,
    )
    assert page.close_calls == 1
    assert adapter.start_calls == 1
    assert adapter.close_calls == 1


def test_one_adapter_is_reused_and_page_count_is_bounded() -> None:
    async def scenario() -> tuple[FakeAdapter, FakePage, FakePage]:
        gate = asyncio.Event()
        first = FakePage(html_response(), content_gate=gate)
        second = FakePage(html_response())
        adapter = FakeAdapter([first, second])
        fallback = BrowserFallback(
            AppConfig(browser_concurrency=1),
            adapter=adapter,
        )
        await fallback.__aenter__()
        first_task = asyncio.create_task(fallback.capture(FSN))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        second_task = asyncio.create_task(fallback.capture("ABCDE12345"))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert adapter.new_page_calls == 1
        gate.set()
        await asyncio.gather(first_task, second_task)
        await fallback.aclose()
        return adapter, first, second

    adapter, first, second = asyncio.run(scenario())
    assert adapter.start_calls == 1
    assert adapter.new_page_calls == 2
    assert adapter.close_calls == 1
    assert first.close_calls == 1
    assert second.close_calls == 1


def test_playwright_adapter_keeps_owned_page_and_immediately_closes_popup() -> None:
    async def scenario() -> tuple[FakeContextPage, FakeContextPage, FakeBrowserContext]:
        owned = FakeContextPage()
        popup = FakeContextPage()
        context = FakeBrowserContext(owned)
        adapter = PlaywrightBrowserAdapter()
        adapter._context = cast(BrowserContext, context)
        context.on("page", adapter._on_context_page)

        returned = await adapter.new_page()
        assert returned is owned
        context.emit_popup(popup)
        await asyncio.sleep(0)

        assert owned.close_calls == 0
        assert popup.close_calls == 1
        await adapter.close()
        return owned, popup, context

    owned, popup, context = asyncio.run(scenario())
    assert owned.close_calls == 0
    assert popup.close_calls == 1
    assert context.close_calls == 1


def test_unused_context_manager_does_not_launch_optional_browser() -> None:
    async def scenario() -> FakeAdapter:
        adapter = FakeAdapter([])
        async with BrowserFallback(AppConfig(), adapter=adapter):
            pass
        return adapter

    adapter = asyncio.run(scenario())
    assert adapter.start_calls == 0
    assert adapter.close_calls == 0


@pytest.mark.parametrize(
    ("status", "code", "retryable"),
    [
        (403, ErrorCode.HTTP_403, True),
        (404, ErrorCode.PAGE_NOT_FOUND, False),
        (429, ErrorCode.HTTP_429, True),
        (503, ErrorCode.HTTP_5XX, True),
    ],
)
def test_http_statuses_map_to_pipeline_errors(
    status: int,
    code: ErrorCode,
    retryable: bool,
) -> None:
    async def scenario() -> tuple[PipelineError, FakePage]:
        page = FakePage(html_response(status=status))
        fallback = BrowserFallback(AppConfig(), adapter=FakeAdapter([page]))
        async with fallback:
            with pytest.raises(PipelineError) as caught:
                await fallback.capture(FSN)
        return caught.value, page

    error, page = asyncio.run(scenario())
    assert error.code is code
    assert error.stage is Stage.BROWSER
    assert error.retryable is retryable
    assert error.http_status == status
    assert page.close_calls == 1


def test_navigation_timeout_is_retryable_and_page_is_closed() -> None:
    async def scenario() -> tuple[PipelineError, FakePage]:
        page = FakePage(
            html_response(),
            goto_error=PlaywrightTimeoutError("navigation timed out"),
        )
        fallback = BrowserFallback(AppConfig(), adapter=FakeAdapter([page]))
        async with fallback:
            with pytest.raises(PipelineError) as caught:
                await fallback.capture(FSN)
        return caught.value, page

    error, page = asyncio.run(scenario())
    assert error.code is ErrorCode.PAGE_TIMEOUT
    assert error.stage is Stage.BROWSER
    assert error.retryable
    assert page.close_calls == 1


def test_gallery_wait_timeout_is_not_silently_returned_as_empty_capture() -> None:
    async def scenario() -> tuple[PipelineError, FakePage]:
        page = FakePage(
            html_response(),
            wait_error=PlaywrightTimeoutError("selector timed out"),
        )
        fallback = BrowserFallback(AppConfig(), adapter=FakeAdapter([page]))
        async with fallback:
            with pytest.raises(PipelineError) as caught:
                await fallback.capture(FSN)
        return caught.value, page

    error, page = asyncio.run(scenario())
    assert error.code is ErrorCode.GALLERY_NOT_FOUND
    assert error.stage is Stage.BROWSER
    assert error.retryable
    assert page.close_calls == 1


def test_network_json_can_supply_evidence_when_dom_boundary_times_out() -> None:
    async def scenario() -> BrowserCapture:
        product = FakeResponse(
            url="https://1.api.flipkart.com/product-data",
            body=json.dumps({"@type": "Product", "sku": FSN, "image": []}).encode(),
        )
        page = FakePage(
            html_response(),
            network_responses=(product,),
            wait_error=PlaywrightTimeoutError("no known DOM boundary"),
        )
        fallback = BrowserFallback(AppConfig(), adapter=FakeAdapter([page]))
        async with fallback:
            return await fallback.capture(FSN)

    capture = asyncio.run(scenario())
    assert capture.network_json == ({"@type": "Product", "sku": FSN, "image": []},)


def test_browser_crash_and_start_failure_map_to_stable_error() -> None:
    async def crash_scenario() -> tuple[PipelineError, FakePage]:
        page = FakePage(
            html_response(),
            goto_error=PlaywrightError("Target page, context or browser has been closed"),
        )
        fallback = BrowserFallback(AppConfig(), adapter=FakeAdapter([page]))
        async with fallback:
            with pytest.raises(PipelineError) as caught:
                await fallback.capture(FSN)
        return caught.value, page

    async def start_scenario() -> PipelineError:
        fallback = BrowserFallback(
            AppConfig(),
            adapter=FakeAdapter([], start_error=RuntimeError("browser missing")),
        )
        with pytest.raises(PipelineError) as caught:
            async with fallback:
                await fallback.capture(FSN)
        return caught.value

    crash, page = asyncio.run(crash_scenario())
    startup = asyncio.run(start_scenario())
    assert crash.code is ErrorCode.BROWSER_CRASH and crash.retryable
    assert startup.code is ErrorCode.BROWSER_CRASH and startup.retryable
    assert page.close_calls == 1


def test_crashed_context_is_restarted_before_the_next_capture() -> None:
    async def scenario() -> tuple[FakeAdapter, BrowserCapture]:
        crashed = FakePage(
            html_response(),
            goto_error=PlaywrightError("Target page, context or browser has been closed"),
        )
        healthy = FakePage(html_response())
        adapter = FakeAdapter([crashed, healthy])
        async with BrowserFallback(AppConfig(), adapter=adapter) as fallback:
            with pytest.raises(PipelineError, match="Browser operation failed"):
                await fallback.capture(FSN)
            capture = await fallback.capture(FSN)
        return adapter, capture

    adapter, capture = asyncio.run(scenario())
    assert capture.snapshot.requested_fsn == FSN
    assert adapter.start_calls == 2
    assert adapter.close_calls == 2


def test_browser_json_count_cap_fails_closed_as_partial() -> None:
    async def scenario() -> PipelineError:
        network = tuple(
            FakeResponse(
                url=f"https://www.flipkart.com/api/gallery/{index}",
                body=json.dumps({"index": index}).encode(),
            )
            for index in range(3)
        )
        page = FakePage(html_response(), network_responses=network)
        fallback = BrowserFallback(
            AppConfig(max_browser_json_responses=2),
            adapter=FakeAdapter([page]),
        )
        async with fallback:
            with pytest.raises(PipelineError) as caught:
                await fallback.capture(FSN)
        return caught.value

    error = asyncio.run(scenario())
    assert error.code is ErrorCode.PARTIAL_GALLERY
    assert error.stage is Stage.BROWSER


def test_out_of_scope_redirect_and_invalid_main_body_lengths_are_rejected() -> None:
    async def scenario(page: FakePage, config: AppConfig) -> PipelineError:
        fallback = BrowserFallback(config, adapter=FakeAdapter([page]))
        async with fallback:
            with pytest.raises(PipelineError) as caught:
                await fallback.capture(FSN)
        return caught.value

    redirect = asyncio.run(
        scenario(
            FakePage(html_response(url="https://example.com/product")),
            AppConfig(),
        )
    )
    oversized = asyncio.run(
        scenario(
            FakePage(html_response(body=b"x" * 101)),
            AppConfig(max_page_bytes=100),
        )
    )
    negative_length = asyncio.run(
        scenario(
            FakePage(html_response(extra_headers={"content-length": "-1"})),
            AppConfig(),
        )
    )
    assert redirect.code is ErrorCode.REDIRECT_OUT_OF_SCOPE
    assert not redirect.retryable
    assert oversized.code is ErrorCode.PAGE_NOT_FOUND
    assert not oversized.retryable
    assert negative_length.code is ErrorCode.PAGE_NOT_FOUND
    assert not negative_length.retryable


def test_cleanup_failure_is_mapped_without_masking_a_primary_failure() -> None:
    async def successful_capture_with_bad_cleanup() -> PipelineError:
        page = FakePage(
            html_response(),
            close_error=RuntimeError("page close failed"),
        )
        fallback = BrowserFallback(AppConfig(), adapter=FakeAdapter([page]))
        async with fallback:
            with pytest.raises(PipelineError) as caught:
                await fallback.capture(FSN)
        return caught.value

    async def http_failure_with_bad_cleanup() -> PipelineError:
        page = FakePage(
            html_response(status=403),
            close_error=RuntimeError("page close failed"),
        )
        fallback = BrowserFallback(AppConfig(), adapter=FakeAdapter([page]))
        async with fallback:
            with pytest.raises(PipelineError) as caught:
                await fallback.capture(FSN)
        return caught.value

    cleanup = asyncio.run(successful_capture_with_bad_cleanup())
    primary = asyncio.run(http_failure_with_bad_cleanup())
    assert cleanup.code is ErrorCode.BROWSER_CRASH
    assert cleanup.stage is Stage.BROWSER
    assert cleanup.retryable
    assert primary.code is ErrorCode.HTTP_403


def test_invalid_and_oversized_scoped_json_are_ignored_under_memory_bound() -> None:
    async def scenario() -> BrowserCapture:
        invalid = FakeResponse(
            url="https://www.flipkart.com/invalid",
            body=b"not-json",
        )
        advertised_oversized = FakeResponse(
            url="https://www.flipkart.com/large",
            body=b"{}",
            extra_headers={"content-length": "1001"},
        )
        advertised_negative = FakeResponse(
            url="https://www.flipkart.com/negative",
            body=b'{"must_not":"appear"}',
            extra_headers={"content-length": "-1"},
        )
        valid = FakeResponse(
            url="https://www.flipkart.com/valid",
            body=b'{"kept":true}',
        )
        page = FakePage(
            html_response(),
            network_responses=(invalid, advertised_oversized, advertised_negative, valid),
        )
        fallback = BrowserFallback(
            AppConfig(max_page_bytes=1000),
            adapter=FakeAdapter([page]),
        )
        async with fallback:
            return await fallback.capture(FSN)

    capture = asyncio.run(scenario())
    assert capture.network_json == ({"kept": True},)


@pytest.mark.live
@pytest.mark.slow
@pytest.mark.skipif(
    os.environ.get("RUN_LIVE_FLIPKART_TESTS") != "1",
    reason="set RUN_LIVE_FLIPKART_TESTS=1 for the bounded live browser probe",
)
def test_live_browser_capture_keeps_raw_main_response() -> None:
    async def scenario() -> BrowserCapture:
        config = AppConfig(
            navigation_timeout_seconds=25.0,
            gallery_timeout_seconds=12.0,
        )
        async with BrowserFallback(config) as fallback:
            return await fallback.capture(FSN)

    capture = asyncio.run(scenario())
    assert capture.snapshot.status_code == 200
    assert capture.snapshot.final_url == PRODUCT_URL
    assert FSN in capture.snapshot.html
    assert "window.__INITIAL_STATE__" in capture.snapshot.html
    assert capture.rendered_html
