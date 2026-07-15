from __future__ import annotations

from io import BytesIO

import httpx
import pytest
from PIL import Image

from flipkart_ai_assisted.config import AppConfig
from flipkart_ai_assisted.image_fetcher import ImageFetcher, validate_image_url
from flipkart_ai_assisted.models import (
    ErrorCode,
    ExtractionStrategy,
    GalleryMedia,
    MediaType,
    PipelineError,
)


async def public_resolver(_host: str) -> list[str]:
    return ["8.8.8.8"]


def image_bytes(format_name: str = "JPEG", size: tuple[int, int] = (120, 120)) -> bytes:
    target = BytesIO()
    Image.new("RGB", size, "white").save(target, format=format_name)
    return target.getvalue()


def media(url: str = "https://rukmini1.flixcart.com/image/example.jpeg") -> GalleryMedia:
    return GalleryMedia(
        requested_fsn="MATEFGWNWFGUHRX2",
        verified_active_fsn="MATEFGWNWFGUHRX2",
        extraction_strategy=ExtractionStrategy.STRUCTURED_DATA,
        gallery_index=0,
        source_path="jsonld[0].image[0]",
        normalized_url=url,
        media_type=MediaType.IMAGE,
        acceptance_reason="active product structured data",
    )


@pytest.mark.parametrize(
    ("format_name", "mime"),
    [("JPEG", "image/jpeg"), ("PNG", "image/png"), ("WEBP", "image/webp")],
)
@pytest.mark.asyncio
async def test_valid_raster_formats(format_name: str, mime: str) -> None:
    body = image_bytes(format_name)

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": mime}, content=body, request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with ImageFetcher(AppConfig(), client=client, resolver=public_resolver) as fetcher:
        result = await fetcher.fetch(media())
    await client.aclose()
    assert result.width == 120
    assert result.content_type == mime
    assert len(result.sha256) == 64


@pytest.mark.asyncio
async def test_html_masquerading_as_image_is_rejected() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "image/jpeg"},
            content=b"<html>blocked</html>",
            request=request,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with ImageFetcher(AppConfig(), client=client, resolver=public_resolver) as fetcher:
        with pytest.raises(PipelineError) as raised:
            await fetcher.fetch(media())
    await client.aclose()
    assert raised.value.code is ErrorCode.INVALID_IMAGE_CONTENT


@pytest.mark.asyncio
async def test_video_mime_is_rejected() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "video/mp4"}, content=b"video", request=request
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with ImageFetcher(AppConfig(), client=client, resolver=public_resolver) as fetcher:
        with pytest.raises(PipelineError) as raised:
            await fetcher.fetch(media())
    await client.aclose()
    assert raised.value.code is ErrorCode.INVALID_IMAGE_CONTENT


@pytest.mark.asyncio
async def test_streamed_oversize_is_rejected() -> None:
    body = image_bytes("PNG")

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "image/png"}, content=body, request=request
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = AppConfig(max_image_bytes=len(body) - 1)
    async with ImageFetcher(config, client=client, resolver=public_resolver) as fetcher:
        with pytest.raises(PipelineError) as raised:
            await fetcher.fetch(media())
    await client.aclose()
    assert raised.value.code is ErrorCode.IMAGE_TOO_LARGE


@pytest.mark.asyncio
async def test_malformed_content_length_is_a_typed_failure() -> None:
    body = image_bytes("JPEG")

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "image/jpeg", "content-length": "not-a-number"},
            content=body,
            request=request,
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with ImageFetcher(AppConfig(), client=client, resolver=public_resolver) as fetcher:
        with pytest.raises(PipelineError) as raised:
            await fetcher.fetch(media())
    await client.aclose()
    assert raised.value.code is ErrorCode.INVALID_IMAGE_CONTENT


@pytest.mark.asyncio
async def test_excessive_pixels_are_rejected_before_full_decode() -> None:
    body = image_bytes("PNG", (200, 200))

    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"content-type": "image/png"}, content=body, request=request
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    config = AppConfig(max_image_pixels=10_000)
    async with ImageFetcher(config, client=client, resolver=public_resolver) as fetcher:
        with pytest.raises(PipelineError) as raised:
            await fetcher.fetch(media())
    await client.aclose()
    assert raised.value.code is ErrorCode.IMAGE_TOO_LARGE


@pytest.mark.asyncio
async def test_redirect_to_disallowed_host_is_rejected() -> None:
    async def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            302, headers={"location": "https://evil.example/image.jpg"}, request=request
        )

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    async with ImageFetcher(AppConfig(), client=client, resolver=public_resolver) as fetcher:
        with pytest.raises(PipelineError) as raised:
            await fetcher.fetch(media())
    await client.aclose()
    assert raised.value.code is ErrorCode.INVALID_IMAGE_URL


def test_url_syntax_rejects_http_credentials_private_and_video() -> None:
    suffixes = (".flixcart.com",)
    for url in (
        "http://rukmini1.flixcart.com/x.jpg",
        "https://user:secret@rukmini1.flixcart.com/x.jpg",
        "https://127.0.0.1/x.jpg",
        "https://rukmini1.flixcart.com/x.mp4",
    ):
        with pytest.raises(PipelineError):
            validate_image_url(url, suffixes)


def test_vetted_flixcart_subdomains_are_allowed_but_lookalikes_are_not() -> None:
    suffixes = (".flixcart.com",)
    assert (
        validate_image_url("https://new-image-cdn.flixcart.com/image/a.webp", suffixes)
        == "https://new-image-cdn.flixcart.com/image/a.webp"
    )
    for url in (
        "https://evilflixcart.com/image/a.webp",
        "https://flixcart.com.evil.example/image/a.webp",
        "https://flixcart.com/image/a.webp",
    ):
        with pytest.raises(PipelineError) as raised:
            validate_image_url(url, suffixes)
        assert raised.value.code is ErrorCode.INVALID_IMAGE_URL
