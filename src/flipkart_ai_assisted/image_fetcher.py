"""Bounded in-memory product-image retrieval and validation.

The fetcher treats gallery URLs as untrusted even after extraction.  It checks
the HTTPS destination, DNS answers, every redirect, MIME type, magic bytes,
body size, decoded dimensions, and animation before bytes can reach OCR.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import socket
import time
from collections.abc import Awaitable, Callable
from io import BytesIO
from urllib.parse import urljoin, urlsplit, urlunsplit

import httpx
from PIL import Image, UnidentifiedImageError

from .config import AppConfig
from .models import (
    DownloadedImage,
    ErrorCode,
    GalleryMedia,
    PipelineError,
    Stage,
    parse_retry_after,
)

Resolver = Callable[[str], Awaitable[list[str]]]
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_VIDEO_EXTENSIONS = (".mp4", ".webm", ".m3u8", ".mov", ".avi", ".mkv")


def normalized_image_url(url: str) -> str:
    """Normalize URL identity without changing meaningful CDN query options."""

    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().rstrip(".")
    port = parts.port
    netloc = host if port in (None, 443) else f"{host}:{port}"
    return urlunsplit((parts.scheme.lower(), netloc, parts.path, parts.query, ""))


def _is_allowed_hostname(host: str, suffixes: tuple[str, ...]) -> bool:
    host = host.lower().rstrip(".")
    for suffix in suffixes:
        normalized = suffix.lower().rstrip(".")
        if normalized.startswith("."):
            if host.endswith(normalized) and host != normalized[1:]:
                return True
        elif host == normalized:
            return True
    return False


def validate_image_url(url: str, allowed_suffixes: tuple[str, ...]) -> str:
    """Validate URL syntax and allowlist membership before any DNS/network IO."""

    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError as exc:
        raise PipelineError(
            ErrorCode.INVALID_IMAGE_URL,
            "Malformed image URL",
            stage=Stage.IMAGE_DOWNLOAD,
            retryable=False,
        ) from exc
    host = (parts.hostname or "").lower().rstrip(".")
    if parts.scheme.lower() != "https" or not host or parts.username or parts.password:
        raise PipelineError(
            ErrorCode.INVALID_IMAGE_URL,
            "Image URL must be credential-free HTTPS",
            stage=Stage.IMAGE_DOWNLOAD,
            retryable=False,
            url=url,
        )
    if port not in (None, 443):
        raise PipelineError(
            ErrorCode.INVALID_IMAGE_URL,
            "Non-standard image URL port rejected",
            stage=Stage.IMAGE_DOWNLOAD,
            retryable=False,
            url=url,
        )
    if parts.path.lower().endswith(_VIDEO_EXTENSIONS):
        raise PipelineError(
            ErrorCode.INVALID_IMAGE_CONTENT,
            "Video URL rejected before download",
            stage=Stage.IMAGE_DOWNLOAD,
            retryable=False,
            url=url,
        )
    if not _is_allowed_hostname(host, allowed_suffixes):
        raise PipelineError(
            ErrorCode.INVALID_IMAGE_URL,
            f"Image host is outside the observed media allowlist: {host}",
            stage=Stage.IMAGE_DOWNLOAD,
            retryable=False,
            url=url,
        )
    return normalized_image_url(url)


async def _system_resolver(host: str) -> list[str]:
    def resolve() -> list[str]:
        return sorted(
            {str(item[4][0]) for item in socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)}
        )

    return await asyncio.to_thread(resolve)


def _globally_routable(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return False
    return bool(ip.is_global and not ip.is_multicast and not ip.is_unspecified)


def detect_image_format(content: bytes) -> str | None:
    """Return a MIME suffix from magic bytes, never from an untrusted header."""

    if content.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if content.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "webp"
    return None


class ImageFetcher:
    """Reusable async fetcher with a separate image concurrency bound."""

    def __init__(
        self,
        config: AppConfig,
        *,
        client: httpx.AsyncClient | None = None,
        resolver: Resolver | None = None,
    ) -> None:
        self.config = config
        self._owned_client = client is None
        timeout = httpx.Timeout(
            connect=config.connect_timeout_seconds,
            read=config.image_timeout_seconds,
            write=config.image_timeout_seconds,
            pool=config.connect_timeout_seconds,
        )
        self._client = client or httpx.AsyncClient(
            timeout=timeout,
            trust_env=False,
            follow_redirects=False,
            # The decoder intentionally supports only JPEG, PNG, and WebP. Do
            # not negotiate AVIF and then turn a server-selected format into an
            # avoidable unresolved result.
            headers={"User-Agent": config.user_agent, "Accept": "image/webp,image/png,image/jpeg"},
            limits=httpx.Limits(
                max_connections=config.image_concurrency,
                max_keepalive_connections=config.image_concurrency,
            ),
        )
        self._resolver = resolver or _system_resolver
        self._semaphore = asyncio.Semaphore(config.image_concurrency)

    async def __aenter__(self) -> ImageFetcher:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        if self._owned_client:
            await self._client.aclose()

    async def _validate_destination(self, url: str) -> str:
        normalized = validate_image_url(url, self.config.allowed_media_host_suffixes)
        host = urlsplit(normalized).hostname
        assert host is not None
        try:
            addresses = await self._resolver(host)
        except OSError as exc:
            raise PipelineError(
                ErrorCode.IMAGE_HTTP_ERROR,
                f"Image host DNS resolution failed: {host}",
                stage=Stage.IMAGE_DOWNLOAD,
                retryable=True,
                url=normalized,
            ) from exc
        if not addresses or any(not _globally_routable(address) for address in addresses):
            raise PipelineError(
                ErrorCode.INVALID_IMAGE_URL,
                "Image host resolved to a non-public destination",
                stage=Stage.IMAGE_DOWNLOAD,
                retryable=False,
                url=normalized,
            )
        return normalized

    async def fetch(self, media: GalleryMedia) -> DownloadedImage:
        """Fetch one image under a hard total redirect/stream deadline."""

        started = time.monotonic()
        try:
            return await asyncio.wait_for(
                self._fetch_inner(media, started),
                timeout=self.config.image_timeout_seconds,
            )
        except TimeoutError as exc:
            raise PipelineError(
                ErrorCode.IMAGE_DOWNLOAD_TIMEOUT,
                f"Image operation exceeded the {self.config.image_timeout_seconds:.3g}s deadline",
                stage=Stage.IMAGE_DOWNLOAD,
                retryable=True,
                url=media.normalized_url,
                image_index=media.gallery_index,
            ) from exc

    async def _fetch_inner(self, media: GalleryMedia, started: float) -> DownloadedImage:
        async with self._semaphore:
            current_url = await self._validate_destination(media.normalized_url)
            try:
                for _redirect in range(4):
                    async with self._client.stream("GET", current_url) as response:
                        if response.status_code in _REDIRECT_STATUSES:
                            location = response.headers.get("location")
                            if not location:
                                raise PipelineError(
                                    ErrorCode.IMAGE_HTTP_ERROR,
                                    "Image redirect omitted Location",
                                    stage=Stage.IMAGE_DOWNLOAD,
                                    retryable=False,
                                    http_status=response.status_code,
                                    url=current_url,
                                    image_index=media.gallery_index,
                                )
                            current_url = await self._validate_destination(
                                urljoin(current_url, location)
                            )
                            continue
                        if response.status_code != 200:
                            raise PipelineError(
                                ErrorCode.IMAGE_HTTP_ERROR,
                                f"Image request returned HTTP {response.status_code}",
                                stage=Stage.IMAGE_DOWNLOAD,
                                retryable=response.status_code in {408, 425, 429}
                                or response.status_code >= 500,
                                http_status=response.status_code,
                                url=current_url,
                                image_index=media.gallery_index,
                                retry_after_seconds=parse_retry_after(
                                    response.headers.get("retry-after")
                                ),
                            )
                        content_type = (
                            response.headers.get("content-type", "").split(";", 1)[0].lower()
                        )
                        if not content_type.startswith("image/") or content_type.startswith(
                            ("image/svg", "image/gif")
                        ):
                            raise PipelineError(
                                ErrorCode.INVALID_IMAGE_CONTENT,
                                f"Unexpected image MIME type: {content_type or 'missing'}",
                                stage=Stage.IMAGE_DOWNLOAD,
                                retryable=False,
                                url=current_url,
                                image_index=media.gallery_index,
                            )
                        advertised = response.headers.get("content-length")
                        if advertised:
                            try:
                                advertised_bytes = int(advertised)
                            except ValueError as exc:
                                raise PipelineError(
                                    ErrorCode.INVALID_IMAGE_CONTENT,
                                    "Image response contained a malformed Content-Length",
                                    stage=Stage.IMAGE_DOWNLOAD,
                                    retryable=False,
                                    url=current_url,
                                    image_index=media.gallery_index,
                                ) from exc
                            if advertised_bytes < 0:
                                raise PipelineError(
                                    ErrorCode.INVALID_IMAGE_CONTENT,
                                    "Image response contained a negative Content-Length",
                                    stage=Stage.IMAGE_DOWNLOAD,
                                    retryable=False,
                                    url=current_url,
                                    image_index=media.gallery_index,
                                )
                            if advertised_bytes > self.config.max_image_bytes:
                                raise PipelineError(
                                    ErrorCode.IMAGE_TOO_LARGE,
                                    "Advertised image body exceeds the byte limit",
                                    stage=Stage.IMAGE_DOWNLOAD,
                                    retryable=False,
                                    url=current_url,
                                    image_index=media.gallery_index,
                                )
                        body = bytearray()
                        async for chunk in response.aiter_bytes():
                            body.extend(chunk)
                            if len(body) > self.config.max_image_bytes:
                                raise PipelineError(
                                    ErrorCode.IMAGE_TOO_LARGE,
                                    "Streamed image body exceeds the byte limit",
                                    stage=Stage.IMAGE_DOWNLOAD,
                                    retryable=False,
                                    url=current_url,
                                    image_index=media.gallery_index,
                                )
                        try:
                            return await asyncio.wait_for(
                                asyncio.to_thread(
                                    self._decode,
                                    media,
                                    bytes(body),
                                    content_type,
                                    time.monotonic() - started,
                                ),
                                timeout=self.config.decode_timeout_seconds,
                            )
                        except TimeoutError as exc:
                            raise PipelineError(
                                ErrorCode.IMAGE_DECODE_FAILED,
                                "Image decoding exceeded the configured hard deadline",
                                stage=Stage.IMAGE_DECODE,
                                retryable=True,
                                url=current_url,
                                image_index=media.gallery_index,
                            ) from exc
                raise PipelineError(
                    ErrorCode.IMAGE_HTTP_ERROR,
                    "Image exceeded the redirect limit",
                    stage=Stage.IMAGE_DOWNLOAD,
                    retryable=False,
                    url=current_url,
                    image_index=media.gallery_index,
                )
            except httpx.TimeoutException as exc:
                raise PipelineError(
                    ErrorCode.IMAGE_DOWNLOAD_TIMEOUT,
                    "Image download timed out",
                    stage=Stage.IMAGE_DOWNLOAD,
                    retryable=True,
                    url=current_url,
                    image_index=media.gallery_index,
                ) from exc
            except httpx.HTTPError as exc:
                raise PipelineError(
                    ErrorCode.IMAGE_HTTP_ERROR,
                    f"Image transport failed: {type(exc).__name__}",
                    stage=Stage.IMAGE_DOWNLOAD,
                    retryable=True,
                    url=current_url,
                    image_index=media.gallery_index,
                ) from exc

    def _decode(
        self, media: GalleryMedia, content: bytes, content_type: str, elapsed: float
    ) -> DownloadedImage:
        decode_started = time.monotonic()
        image_format = detect_image_format(content)
        if image_format is None:
            raise PipelineError(
                ErrorCode.INVALID_IMAGE_CONTENT,
                "Image magic bytes are not JPEG, PNG, or WebP",
                stage=Stage.IMAGE_DECODE,
                retryable=False,
                url=media.normalized_url,
                image_index=media.gallery_index,
            )
        expected_mime = {"jpeg": "image/jpeg", "png": "image/png", "webp": "image/webp"}[
            image_format
        ]
        if content_type not in {
            expected_mime,
            "image/jpg" if image_format == "jpeg" else expected_mime,
        }:
            raise PipelineError(
                ErrorCode.INVALID_IMAGE_CONTENT,
                "Image MIME type disagrees with magic bytes",
                stage=Stage.IMAGE_DECODE,
                retryable=False,
                url=media.normalized_url,
                image_index=media.gallery_index,
            )
        try:
            with Image.open(BytesIO(content)) as image:
                width, height = image.size
                frames = getattr(image, "n_frames", 1)
                if frames != 1:
                    raise PipelineError(
                        ErrorCode.INVALID_IMAGE_CONTENT,
                        "Animated media is not an ordinary product image",
                        stage=Stage.IMAGE_DECODE,
                        retryable=False,
                        url=media.normalized_url,
                        image_index=media.gallery_index,
                    )
                if width * height > self.config.max_image_pixels:
                    raise PipelineError(
                        ErrorCode.IMAGE_TOO_LARGE,
                        "Decoded image exceeds the pixel limit",
                        stage=Stage.IMAGE_DECODE,
                        retryable=False,
                        url=media.normalized_url,
                        image_index=media.gallery_index,
                    )
                if min(width, height) < self.config.min_image_dimension:
                    raise PipelineError(
                        ErrorCode.INVALID_IMAGE_CONTENT,
                        "Image dimensions are too small for reliable OCR",
                        stage=Stage.IMAGE_DECODE,
                        retryable=False,
                        url=media.normalized_url,
                        image_index=media.gallery_index,
                    )
                image.load()
        except PipelineError:
            raise
        except Image.DecompressionBombError as exc:
            raise PipelineError(
                ErrorCode.IMAGE_TOO_LARGE,
                "Image decoder rejected a decompression bomb",
                stage=Stage.IMAGE_DECODE,
                retryable=False,
                url=media.normalized_url,
                image_index=media.gallery_index,
            ) from exc
        except (UnidentifiedImageError, OSError, ValueError) as exc:
            raise PipelineError(
                ErrorCode.IMAGE_DECODE_FAILED,
                f"Image decoder rejected content: {type(exc).__name__}",
                stage=Stage.IMAGE_DECODE,
                retryable=False,
                url=media.normalized_url,
                image_index=media.gallery_index,
            ) from exc
        return DownloadedImage(
            media=media,
            content=content,
            content_type=expected_mime,
            sha256=hashlib.sha256(content).hexdigest(),
            width=width,
            height=height,
            elapsed_seconds=elapsed,
            decode_elapsed_seconds=time.monotonic() - decode_started,
        )
