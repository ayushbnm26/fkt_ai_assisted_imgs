"""Flipkart-specific, provenance-preserving primary-gallery extraction.

The request-first source is a Product JSON-LD record whose ``sku`` exactly
matches the verified active FSN.  Current live evidence (2026-07-13) showed
that its image list matched the four visible gallery images while unrelated
recommendations and variant imagery remained elsewhere in the page state.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .config import AppConfig
from .flipkart_client import initial_state, iter_json_ld, parse_document
from .image_fetcher import validate_image_url
from .models import (
    ErrorCode,
    ExtractionStrategy,
    GalleryExtraction,
    GalleryMedia,
    MediaType,
    PipelineError,
    Stage,
    VerifiedProductPage,
)

_CDN_DIMENSIONS = re.compile(r"/image/(?:\{@width\}|\d+)/(?:\{@height\}|\d+)/", re.I)


def canonical_gallery_url(url: str, size: int) -> str:
    """Choose a deterministic OCR resolution and strip only URL fragments."""

    expanded = (
        url.replace("{@width}", str(size))
        .replace("{@height}", str(size))
        .replace("{@quality}", "70")
    )
    expanded = _CDN_DIMENSIONS.sub(f"/image/{size}/{size}/", expanded)
    parts = urlsplit(expanded)
    return urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))


def _walk_json(value: Any, path: str = "$") -> Iterator[tuple[str, Any]]:
    yield path, value
    if isinstance(value, dict):
        for key, child in value.items():
            yield from _walk_json(child, f"{path}.{key}")
    elif isinstance(value, list):
        for index, child in enumerate(value):
            yield from _walk_json(child, f"{path}[{index}]")


def _matching_product_records(
    values: tuple[Any, ...] | list[Any], fsn: str
) -> list[tuple[str, dict[str, Any]]]:
    records: list[tuple[str, dict[str, Any]]] = []
    for root_index, root in enumerate(values):
        for path, value in _walk_json(root, f"$[{root_index}]"):
            if not isinstance(value, dict):
                continue
            sku = value.get("sku")
            value_type = value.get("@type")
            if (
                isinstance(sku, str)
                and sku.strip().upper() == fsn
                and (value_type == "Product" or "image" in value)
            ):
                records.append((path, value))
    return records


def _record_signature(record: dict[str, Any]) -> tuple[str, ...]:
    images = record.get("image")
    if isinstance(images, str):
        return (images,)
    if isinstance(images, list):
        return tuple(value for value in images if isinstance(value, str))
    return ()


def _asset_identity(url: str) -> str:
    """Compare one asset across observed CDN hosts, dimensions, and quality."""

    path = urlsplit(url).path
    return _CDN_DIMENSIONS.sub("/image/{width}/{height}/", path)


def _nested(value: Any, *path: str) -> Any:
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


def _declared_media_counts(state: dict[str, Any]) -> tuple[int, int] | None:
    counts = _nested(
        state,
        "multiWidgetState",
        "pageDataResponse",
        "pageContext",
        "fdpEventTracking",
        "events",
        "psi",
        "pas",
    )
    if not isinstance(counts, dict):
        return None
    images = counts.get("imagesCount")
    videos = counts.get("videosCount")
    if isinstance(images, int) and isinstance(videos, int) and images >= 0 and videos >= 0:
        return images, videos
    return None


def _widget_metadata(widget: dict[str, Any]) -> tuple[str, str, str, str]:
    tracking = widget.get("tracking")
    if not isinstance(tracking, dict):
        tracking = {}
    layout = widget.get("layoutName") or widget.get("viewType") or ""
    view = widget.get("viewType") or widget.get("layoutName") or ""
    name = widget.get("widgetName") or tracking.get("moduleId") or ""
    product = tracking.get("productId") or widget.get("productId") or ""
    return str(layout), str(view), str(name), str(product).upper()


def _find_gallery_widgets(state: dict[str, Any], fsn: str) -> list[tuple[str, dict[str, Any]]]:
    slots = _nested(state, "multiWidgetState", "widgetsData", "slots")
    if not isinstance(slots, list):
        return []
    found: list[tuple[str, dict[str, Any]]] = []
    for index, slot in enumerate(slots):
        widget = _nested(slot, "slotData", "widget")
        if not isinstance(widget, dict):
            continue
        layout, view, name, product = _widget_metadata(widget)
        metadata = {layout, view, name}
        if (
            "default_fk_pp_multimedia_inline_slider" in metadata
            and "ATLAS_MULTIMEDIA_INLINE_SLIDER" in metadata
            and product == fsn
        ):
            found.append((f"$.multiWidgetState.widgetsData.slots[{index}].slotData.widget", widget))
    return found


def _is_explicit_video(item_value: dict[str, Any]) -> tuple[bool, str]:
    media_value = _nested(item_value, "multiMediaItem_0", "value")
    if isinstance(media_value, dict) and str(media_value.get("contentType", "")).upper() in {
        "YOUTUBE",
        "VIDEO",
    }:
        return True, str(media_value.get("contentType", "")).upper()
    youtube = _nested(item_value, "fkYoutubeData_0", "value", "selected", "value")
    if isinstance(youtube, dict) and str(youtube.get("source", "")).upper() == "YOUTUBE":
        return True, "YOUTUBE"
    video_action = _nested(item_value, "video_0", "action", "tracking")
    if (
        isinstance(video_action, dict)
        and str(video_action.get("contentType", "")).upper() == "VIDEO"
    ):
        return True, "VIDEO"
    return False, ""


def _video_url(item_value: dict[str, Any]) -> str:
    youtube = _nested(item_value, "fkYoutubeData_0", "value", "selected")
    if not isinstance(youtube, dict):
        return ""
    for value in (youtube.get("value"), youtube.get("action")):
        if isinstance(value, dict):
            url = value.get("url") or _nested(value, "params", "url")
            if isinstance(url, str):
                return url
    return ""


def _extract_authoritative_state_gallery(
    *,
    state: dict[str, Any],
    fsn: str,
    config: AppConfig,
    jsonld_records: list[tuple[str, dict[str, Any]]],
) -> GalleryExtraction:
    widgets = _find_gallery_widgets(state, fsn)
    if len(widgets) != 1:
        raise PipelineError(
            ErrorCode.GALLERY_AMBIGUOUS,
            f"Expected one active-FSN multimedia widget, found {len(widgets)}",
            stage=Stage.GALLERY,
            retryable=False,
        )
    widget_path, widget = widgets[0]
    entries = _nested(widget, "data", "dlsData", "multiMediaViewData_0", "value")
    if not isinstance(entries, list) or not entries:
        raise PipelineError(
            ErrorCode.GALLERY_NOT_FOUND,
            "Active multimedia widget did not expose its ordered media list",
            stage=Stage.GALLERY,
            retryable=False,
        )
    if len(entries) > config.max_gallery_images:
        raise PipelineError(
            ErrorCode.IMAGE_LIMIT_EXCEEDED,
            "Complete active gallery exceeds the configured safety limit",
            stage=Stage.GALLERY,
            retryable=False,
        )

    accepted: list[GalleryMedia] = []
    rejected: list[GalleryMedia] = []
    seen: set[str] = set()
    for expected_index, entry in enumerate(entries):
        item_value = entry.get("value") if isinstance(entry, dict) else None
        if not isinstance(item_value, dict) or entry.get("visible") is not True:
            raise PipelineError(
                ErrorCode.PARTIAL_GALLERY,
                "Multimedia list contained a hidden or malformed entry",
                stage=Stage.GALLERY,
                retryable=False,
                image_index=expected_index,
            )
        media_item = item_value.get("multiMediaItem_0")
        tracking = _nested(media_item, "action", "tracking")
        media_value = media_item.get("value") if isinstance(media_item, dict) else None
        if not isinstance(tracking, dict) or str(tracking.get("productId", "")).upper() != fsn:
            raise PipelineError(
                ErrorCode.GALLERY_AMBIGUOUS,
                "Multimedia entry ownership did not match the active FSN",
                stage=Stage.GALLERY,
                retryable=False,
                image_index=expected_index,
            )
        observed_index = media_value.get("index") if isinstance(media_value, dict) else None
        try:
            observed_position = int(tracking.get("position", -1))
        except (TypeError, ValueError):
            observed_position = -1
        if observed_index != expected_index or observed_position != expected_index:
            raise PipelineError(
                ErrorCode.PARTIAL_GALLERY,
                "Multimedia entries were not contiguous and ordered",
                stage=Stage.GALLERY,
                retryable=False,
                image_index=expected_index,
            )
        is_video, video_kind = _is_explicit_video(item_value)
        image_url = _nested(item_value, "image_0", "value", "selected", "value", "dynamicImageUrl")
        if is_video:
            rejected.append(
                GalleryMedia(
                    requested_fsn=fsn,
                    verified_active_fsn=fsn,
                    extraction_strategy=ExtractionStrategy.EMBEDDED_STATE,
                    gallery_index=expected_index,
                    source_path=f"{widget_path}.data.dlsData.multiMediaViewData_0.value[{expected_index}]",
                    original_url=_video_url(item_value) or None,
                    normalized_url=_video_url(item_value),
                    media_type=MediaType.VIDEO,
                    acceptance_reason="",
                    rejection_reason=f"explicit {video_kind.lower()} gallery media",
                )
            )
            continue
        if not isinstance(image_url, str):
            raise PipelineError(
                ErrorCode.GALLERY_AMBIGUOUS,
                "Unknown multimedia entry had neither an image leaf nor explicit video marker",
                stage=Stage.GALLERY,
                retryable=False,
                image_index=expected_index,
            )
        candidate = canonical_gallery_url(image_url, config.moderate_image_size)
        try:
            normalized = validate_image_url(candidate, config.allowed_media_host_suffixes)
        except PipelineError as exc:
            raise PipelineError(
                ErrorCode.GALLERY_AMBIGUOUS,
                "Owned gallery image URL failed destination validation",
                stage=Stage.GALLERY,
                retryable=False,
                image_index=expected_index,
            ) from exc
        if normalized in seen:
            continue
        seen.add(normalized)
        accepted.append(
            GalleryMedia(
                requested_fsn=fsn,
                verified_active_fsn=fsn,
                extraction_strategy=ExtractionStrategy.EMBEDDED_STATE,
                gallery_index=expected_index,
                source_path=(
                    f"{widget_path}.data.dlsData.multiMediaViewData_0.value[{expected_index}]"
                    ".value.image_0.value.selected.value.dynamicImageUrl"
                ),
                original_url=image_url,
                normalized_url=normalized,
                media_type=MediaType.IMAGE,
                acceptance_reason="unique multimedia widget and per-item productId match active FSN",
            )
        )

    if not accepted:
        raise PipelineError(
            ErrorCode.NO_PRODUCT_IMAGES,
            "Active gallery contained no ordinary product images",
            stage=Stage.GALLERY,
            retryable=False,
        )
    declared = _declared_media_counts(state)
    if declared is None or declared != (len(accepted), len(rejected)):
        raise PipelineError(
            ErrorCode.PARTIAL_GALLERY,
            "Extracted image/video counts did not match the page's declared gallery counts",
            stage=Stage.GALLERY,
            retryable=False,
        )
    signatures = {_record_signature(record) for _path, record in jsonld_records}
    if len(signatures) != 1:
        raise PipelineError(
            ErrorCode.GALLERY_AMBIGUOUS,
            "Product JSON-LD was missing or disagreed across active-FSN records",
            stage=Stage.GALLERY,
            retryable=False,
        )
    structured_assets = tuple(_asset_identity(url) for url in next(iter(signatures)))
    state_assets = tuple(
        _asset_identity(item.original_url or item.normalized_url) for item in accepted
    )
    if structured_assets != state_assets:
        raise PipelineError(
            ErrorCode.PARTIAL_GALLERY,
            "Embedded gallery did not match the Product JSON-LD image order/set",
            stage=Stage.GALLERY,
            retryable=False,
        )
    return GalleryExtraction(
        requested_fsn=fsn,
        active_fsn=fsn,
        strategy=ExtractionStrategy.EMBEDDED_STATE,
        accepted=tuple(accepted),
        rejected=tuple(rejected),
        complete=True,
        ownership_evidence=(
            f"{widget_path}: unique matching widget; per-item productId={fsn}; "
            "declared counts and Product JSON-LD corroborated"
        ),
    )


def _extract_record(
    *,
    fsn: str,
    path: str,
    record: dict[str, Any],
    strategy: ExtractionStrategy,
    config: AppConfig,
) -> GalleryExtraction:
    raw_images = record.get("image")
    if isinstance(raw_images, str):
        raw_values: list[Any] = [raw_images]
    elif isinstance(raw_images, list):
        raw_values = raw_images
    else:
        raise PipelineError(
            ErrorCode.NO_PRODUCT_IMAGES,
            "Matching active Product record did not contain an image list",
            stage=Stage.GALLERY,
            retryable=False,
        )
    if not raw_values:
        raise PipelineError(
            ErrorCode.NO_PRODUCT_IMAGES,
            "Active Product gallery image list was empty",
            stage=Stage.GALLERY,
            retryable=False,
        )
    if len(raw_values) > config.max_gallery_images:
        raise PipelineError(
            ErrorCode.IMAGE_LIMIT_EXCEEDED,
            "Complete active gallery exceeds the configured safety limit",
            stage=Stage.GALLERY,
            retryable=False,
        )

    accepted: list[GalleryMedia] = []
    seen: set[str] = set()
    for index, raw in enumerate(raw_values):
        if not isinstance(raw, str):
            raise PipelineError(
                ErrorCode.GALLERY_AMBIGUOUS,
                "Active Product image list contained a non-URL value",
                stage=Stage.GALLERY,
                retryable=False,
            )
        candidate = canonical_gallery_url(raw, config.moderate_image_size)
        try:
            normalized = validate_image_url(candidate, config.allowed_media_host_suffixes)
        except PipelineError as exc:
            raise PipelineError(
                ErrorCode.GALLERY_AMBIGUOUS,
                "Active Product image URL failed gallery validation",
                stage=Stage.GALLERY,
                retryable=False,
                image_index=index,
            ) from exc
        if normalized in seen:
            continue
        seen.add(normalized)
        accepted.append(
            GalleryMedia(
                requested_fsn=fsn,
                verified_active_fsn=fsn,
                extraction_strategy=strategy,
                gallery_index=index,
                source_path=f"{path}.image[{index}]",
                original_url=raw,
                normalized_url=normalized,
                media_type=MediaType.IMAGE,
                acceptance_reason="Product record sku equals verified active FSN",
            )
        )
    if not accepted:
        raise PipelineError(
            ErrorCode.NO_PRODUCT_IMAGES,
            "Active Product gallery contained no distinct valid images",
            stage=Stage.GALLERY,
            retryable=False,
        )

    rejected: list[GalleryMedia] = []
    video = record.get("video")
    video_values = video if isinstance(video, list) else [video] if video else []
    for offset, value in enumerate(video_values):
        if isinstance(value, dict):
            raw_url = value.get("contentUrl") or value.get("embedUrl") or ""
        else:
            raw_url = value if isinstance(value, str) else ""
        rejected.append(
            GalleryMedia(
                requested_fsn=fsn,
                verified_active_fsn=fsn,
                extraction_strategy=strategy,
                gallery_index=len(raw_values) + offset,
                source_path=f"{path}.video[{offset}]",
                original_url=raw_url or None,
                normalized_url=raw_url,
                media_type=MediaType.VIDEO,
                acceptance_reason="",
                rejection_reason="non-image gallery media",
            )
        )
    return GalleryExtraction(
        requested_fsn=fsn,
        active_fsn=fsn,
        strategy=strategy,
        accepted=tuple(accepted),
        rejected=tuple(rejected),
        complete=True,
        ownership_evidence=f"{path}.sku={fsn}",
    )


class FlipkartGalleryExtractor:
    """Ordered request/network/DOM extraction adapter for one verified page."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config

    def extract(
        self,
        page: VerifiedProductPage,
        *,
        network_json: tuple[Any, ...] = (),
        rendered_html: str | None = None,
    ) -> GalleryExtraction:
        if page.active_fsn != page.snapshot.requested_fsn:
            raise PipelineError(
                ErrorCode.PRODUCT_ID_MISMATCH,
                "Gallery extraction refused an unverified active FSN",
                stage=Stage.GALLERY,
                retryable=False,
            )
        fsn = page.active_fsn
        document = parse_document(page.snapshot.html)

        state = initial_state(document)
        structured = _matching_product_records(list(iter_json_ld(document)), fsn)
        if state is not None:
            widgets = _find_gallery_widgets(state, fsn)
            if widgets:
                return _extract_authoritative_state_gallery(
                    state=state,
                    fsn=fsn,
                    config=self.config,
                    jsonld_records=structured,
                )

        if network_json:
            # A generic Product/JSON-LD response is identity corroboration, not
            # proof of complete gallery membership. Accept browser network data
            # only when it contains the same owned multimedia widget, per-item
            # ownership, declared counts, and JSON-LD agreement required from
            # the main document.
            network_states = [
                value
                for value in network_json
                if isinstance(value, dict) and _find_gallery_widgets(value, fsn)
            ]
            if len(network_states) > 1:
                raise PipelineError(
                    ErrorCode.GALLERY_AMBIGUOUS,
                    "Multiple network responses exposed active-FSN gallery widgets",
                    stage=Stage.GALLERY,
                    retryable=False,
                )
            if network_states:
                return _extract_authoritative_state_gallery(
                    state=network_states[0],
                    fsn=fsn,
                    config=self.config,
                    jsonld_records=structured,
                )

        # Rendered DOM is retained as diagnostic evidence only. The currently
        # observed boundary has extra thumbnails/overlays and no independent
        # declared count, so treating a DOM/JSON-LD subset as complete could
        # create a false No. A future adapter may enable this only after an
        # observed count/order invariant is fixture-tested.
        _ = rendered_html

        raise PipelineError(
            ErrorCode.GALLERY_NOT_FOUND,
            "No complete active-FSN primary gallery was found by an owned extraction path",
            stage=Stage.GALLERY,
            retryable=False,
        )

    def _one_unambiguous_record(
        self,
        records: list[tuple[str, dict[str, Any]]],
        fsn: str,
        strategy: ExtractionStrategy,
    ) -> GalleryExtraction:
        signatures = {_record_signature(record) for _path, record in records}
        if len(signatures) != 1:
            raise PipelineError(
                ErrorCode.GALLERY_AMBIGUOUS,
                "Multiple active-FSN Product records disagree on gallery membership",
                stage=Stage.GALLERY,
                retryable=False,
            )
        path, record = records[0]
        return _extract_record(
            fsn=fsn,
            path=path,
            record=record,
            strategy=strategy,
            config=self.config,
        )

    def _extract_proven_dom_fixture(self, html: str, fsn: str) -> GalleryExtraction | None:
        """Strict DOM fallback used only with an explicit active-gallery boundary.

        Current production pages prefer JSON-LD/initial state.  A DOM is accepted
        only when the container itself carries both ``data-primary-gallery`` and
        exact ``data-fsn`` ownership evidence.  Hashed CSS classes alone are not
        treated as proof and broad page-wide ``img`` collection is never used.
        """

        pattern = re.compile(
            r"<(?P<tag>[a-z0-9]+)[^>]*data-primary-gallery=[\"']true[\"'][^>]*"
            r"data-fsn=[\"'](?P<fsn>[A-Za-z0-9]+)[\"'][^>]*>(?P<body>.*?)</(?P=tag)>",
            re.I | re.S,
        )
        matches = [match for match in pattern.finditer(html) if match.group("fsn").upper() == fsn]
        if len(matches) != 1:
            return None
        body = matches[0].group("body")
        urls: list[str] = []
        for attr_match in re.finditer(r"\b(?:src|data-src)=[\"']([^\"']+)[\"']", body, re.I):
            urls.append(attr_match.group(1))
        for srcset_match in re.finditer(r"\bsrcset=[\"']([^\"']+)[\"']", body, re.I):
            candidates = [item.strip().split()[0] for item in srcset_match.group(1).split(",")]
            if candidates:
                urls.append(candidates[-1])
        record: dict[str, Any] = {"@type": "Product", "sku": fsn, "image": urls}
        return _extract_record(
            fsn=fsn,
            path="dom[data-primary-gallery=true]",
            record=record,
            strategy=ExtractionStrategy.DOM_PRIMARY_GALLERY,
            config=self.config,
        )
