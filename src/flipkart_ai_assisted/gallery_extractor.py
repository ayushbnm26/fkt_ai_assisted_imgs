"""Flipkart-specific, provenance-preserving primary-gallery extraction.

The request-first source is a Product JSON-LD record whose ``sku`` exactly
matches the verified active FSN.  Current live evidence (2026-07-13) showed
that its image list matched the four visible gallery images while unrelated
recommendations and variant imagery remained elsewhere in the page state.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from html.parser import HTMLParser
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


@dataclass(slots=True)
class _DOMGalleryCandidate:
    fsn: str
    declared_image_count: str
    urls: list[str]
    malformed_images: int = 0


class _PrimaryGalleryHTMLParser(HTMLParser):
    """Collect images only inside an explicitly owned primary-gallery boundary."""

    _VOID_TAGS = frozenset(
        {
            "area",
            "base",
            "br",
            "col",
            "embed",
            "hr",
            "img",
            "input",
            "link",
            "meta",
            "param",
            "source",
            "track",
            "wbr",
        }
    )

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.candidates: list[_DOMGalleryCandidate] = []
        self._open_candidates: list[_DOMGalleryCandidate] = []
        self._stack: list[tuple[str, _DOMGalleryCandidate | None]] = []
        self.malformed = False

    @property
    def has_unclosed_gallery(self) -> bool:
        return bool(self._open_candidates)

    @staticmethod
    def _attrs(attrs: list[tuple[str, str | None]]) -> dict[str, str]:
        return {key.lower(): value or "" for key, value in attrs}

    @staticmethod
    def _image_url(attrs: dict[str, str]) -> str | None:
        for key in ("data-srcset", "srcset"):
            srcset = attrs.get(key, "")
            if srcset:
                candidates = [item.strip().split()[0] for item in srcset.split(",") if item.strip()]
                if candidates:
                    return candidates[-1]
        for key in ("data-src", "src"):
            if value := attrs.get(key, "").strip():
                return value
        return None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        normalized = tag.lower()
        values = self._attrs(attrs)
        if normalized == "img":
            image_url = self._image_url(values)
            for candidate in self._open_candidates:
                if image_url is None:
                    candidate.malformed_images += 1
                else:
                    candidate.urls.append(image_url)

        opened: _DOMGalleryCandidate | None = None
        if values.get("data-primary-gallery", "").lower() == "true":
            opened = _DOMGalleryCandidate(
                fsn=values.get("data-fsn", "").strip().upper(),
                declared_image_count=values.get("data-image-count", "").strip(),
                urls=[],
            )
            self.candidates.append(opened)
            self._open_candidates.append(opened)
        if normalized not in self._VOID_TAGS:
            self._stack.append((normalized, opened))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        normalized = tag.lower()
        if normalized not in self._VOID_TAGS:
            self.handle_endtag(normalized)

    def handle_endtag(self, tag: str) -> None:
        normalized = tag.lower()
        if not self._stack:
            self.malformed = True
            return
        opened_tag, candidate = self._stack.pop()
        if opened_tag != normalized:
            self.malformed = True
        if candidate is not None:
            if not self._open_candidates or self._open_candidates[-1] is not candidate:
                self.malformed = True
                if candidate in self._open_candidates:
                    self._open_candidates.remove(candidate)
            else:
                self._open_candidates.pop()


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


def _canonical_record_asset_sets(
    records: list[tuple[str, dict[str, Any]]],
) -> tuple[frozenset[str], ...]:
    return tuple(
        frozenset(_asset_identity(url) for url in _record_signature(record))
        for _path, record in records
    )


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
    if isinstance(media_value, dict):
        content_type = str(media_value.get("contentType", "")).strip().upper()
        # The owned widget defines ordinary images positively as IMAGE. Any
        # other explicit media type is excluded; the declared image/video
        # counts below must still corroborate the resulting partition.
        if content_type and content_type != "IMAGE":
            return True, content_type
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
            content_type = (
                str(media_value.get("contentType", "")).strip().upper()
                if isinstance(media_value, dict)
                else ""
            )
            component_keys = sorted(str(key) for key in item_value if str(key).endswith("_0"))
            raise PipelineError(
                ErrorCode.GALLERY_AMBIGUOUS,
                "Unknown multimedia entry had neither an image leaf nor explicit non-image "
                f"marker (contentType={content_type or 'missing'}; "
                f"components={','.join(component_keys) or 'none'})",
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
    structured_asset_sets = _canonical_record_asset_sets(jsonld_records)
    if not structured_asset_sets or any(not assets for assets in structured_asset_sets):
        raise PipelineError(
            ErrorCode.GALLERY_AMBIGUOUS,
            "Product JSON-LD was missing usable active-FSN image corroboration",
            stage=Stage.GALLERY,
            retryable=False,
        )
    state_assets = frozenset(
        _asset_identity(item.original_url or item.normalized_url) for item in accepted
    )
    all_structured_assets = frozenset(asset for assets in structured_asset_sets for asset in assets)
    outside_assets = all_structured_assets - state_assets
    if outside_assets:
        raise PipelineError(
            ErrorCode.PARTIAL_GALLERY,
            "Product JSON-LD contained canonical assets outside the owned embedded gallery",
            stage=Stage.GALLERY,
            retryable=False,
        )
    corroboration = (
        "exact canonical Product JSON-LD set agreement"
        if all(assets == state_assets for assets in structured_asset_sets)
        else "non-conflicting canonical Product JSON-LD subset corroboration"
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
            f"declared counts and {corroboration}"
        ),
    )


def _extract_record(
    *,
    fsn: str,
    path: str,
    record: dict[str, Any],
    strategy: ExtractionStrategy,
    config: AppConfig,
    complete: bool,
    ownership_evidence: str,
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
        complete=complete,
        ownership_evidence=ownership_evidence,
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

        if rendered_html:
            dom_gallery = self._extract_proven_dom_fixture(rendered_html, fsn, structured)
            if dom_gallery is not None:
                return dom_gallery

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
            complete=False,
            ownership_evidence=(
                f"{path}.sku={fsn}; Product JSON-LD membership alone does not prove completeness"
            ),
        )

    def _extract_proven_dom_fixture(
        self,
        html: str,
        fsn: str,
        jsonld_records: list[tuple[str, dict[str, Any]]],
    ) -> GalleryExtraction | None:
        """Strict DOM fallback used only with an explicit active-gallery boundary.

        A DOM is accepted only when the container carries exact active-FSN
        ownership, an explicit ordinary-image count, and a canonical image set
        that exactly agrees with every active-FSN Product JSON-LD record. Hashed
        CSS classes alone are not proof and page-wide ``img`` collection is never
        used.
        """

        parser = _PrimaryGalleryHTMLParser()
        try:
            parser.feed(html)
            parser.close()
        except Exception as exc:
            raise PipelineError(
                ErrorCode.PARTIAL_GALLERY,
                f"Rendered primary-gallery HTML could not be parsed: {type(exc).__name__}",
                stage=Stage.GALLERY,
                retryable=False,
            ) from exc
        matches = [candidate for candidate in parser.candidates if candidate.fsn == fsn]
        if not matches:
            return None
        if len(matches) != 1:
            raise PipelineError(
                ErrorCode.GALLERY_AMBIGUOUS,
                f"Expected one explicit active-FSN DOM gallery boundary, found {len(matches)}",
                stage=Stage.GALLERY,
                retryable=False,
            )
        candidate = matches[0]
        if parser.malformed or parser.has_unclosed_gallery or candidate.malformed_images:
            raise PipelineError(
                ErrorCode.PARTIAL_GALLERY,
                "Rendered primary-gallery boundary contained malformed markup or image entries",
                stage=Stage.GALLERY,
                retryable=False,
            )
        if not re.fullmatch(r"\d+", candidate.declared_image_count):
            raise PipelineError(
                ErrorCode.PARTIAL_GALLERY,
                "Rendered primary-gallery boundary omitted a valid explicit image count",
                stage=Stage.GALLERY,
                retryable=False,
            )
        declared_count = int(candidate.declared_image_count)
        if declared_count <= 0:
            raise PipelineError(
                ErrorCode.NO_PRODUCT_IMAGES,
                "Rendered primary-gallery boundary declared no ordinary product images",
                stage=Stage.GALLERY,
                retryable=False,
            )
        if declared_count > self.config.max_gallery_images:
            raise PipelineError(
                ErrorCode.IMAGE_LIMIT_EXCEEDED,
                "Complete rendered gallery exceeds the configured safety limit",
                stage=Stage.GALLERY,
                retryable=False,
            )
        if len(candidate.urls) != declared_count:
            raise PipelineError(
                ErrorCode.PARTIAL_GALLERY,
                "Rendered primary-gallery image count did not match its explicit count",
                stage=Stage.GALLERY,
                retryable=False,
            )

        path = "dom[data-primary-gallery=true][data-fsn][data-image-count]"
        record: dict[str, Any] = {
            "@type": "Product",
            "sku": fsn,
            "image": candidate.urls,
        }
        extracted = _extract_record(
            fsn=fsn,
            path=path,
            record=record,
            strategy=ExtractionStrategy.DOM_PRIMARY_GALLERY,
            config=self.config,
            complete=False,
            ownership_evidence=f"{path}: exact data-fsn={fsn}",
        )
        if len(extracted.accepted) != declared_count:
            raise PipelineError(
                ErrorCode.PARTIAL_GALLERY,
                "Rendered primary-gallery count included duplicate or invalid image URLs",
                stage=Stage.GALLERY,
                retryable=False,
            )

        structured_asset_sets = _canonical_record_asset_sets(jsonld_records)
        if not structured_asset_sets or any(not assets for assets in structured_asset_sets):
            raise PipelineError(
                ErrorCode.GALLERY_AMBIGUOUS,
                "Rendered gallery lacked usable active-FSN Product JSON-LD corroboration",
                stage=Stage.GALLERY,
                retryable=False,
            )
        dom_assets = frozenset(
            _asset_identity(item.original_url or item.normalized_url) for item in extracted.accepted
        )
        if any(assets != dom_assets for assets in structured_asset_sets):
            raise PipelineError(
                ErrorCode.PARTIAL_GALLERY,
                "Rendered primary-gallery canonical set did not exactly match Product JSON-LD",
                stage=Stage.GALLERY,
                retryable=False,
            )
        return GalleryExtraction(
            requested_fsn=fsn,
            active_fsn=fsn,
            strategy=ExtractionStrategy.DOM_PRIMARY_GALLERY,
            accepted=extracted.accepted,
            rejected=extracted.rejected,
            complete=True,
            ownership_evidence=(
                f"{path}: exact data-fsn={fsn}; explicit image count={declared_count}; "
                "exact canonical Product JSON-LD set agreement"
            ),
        )
