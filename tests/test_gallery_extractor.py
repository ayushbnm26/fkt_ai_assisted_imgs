from __future__ import annotations

import copy
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from flipkart_ai_assisted.config import AppConfig
from flipkart_ai_assisted.flipkart_client import (
    initial_state,
    iter_json_ld,
    parse_document,
    verify_product_identity,
)
from flipkart_ai_assisted.gallery_extractor import (
    FlipkartGalleryExtractor,
    canonical_gallery_url,
)
from flipkart_ai_assisted.models import (
    ErrorCode,
    ExtractionStrategy,
    MediaType,
    PageSnapshot,
    PipelineError,
    Stage,
    VerifiedProductPage,
)

FSN = "MATEFGWNWFGUHRX2"
CHILD_FSN = "CHILD12345ABCDE"
FIXTURE_DIR = Path(__file__).parent / "fixtures"
PAGE_FIXTURE = FIXTURE_DIR / "flipkart_product_gallery.html"
DOM_FIXTURE = FIXTURE_DIR / "rendered_primary_gallery.html"
_DEFAULT = object()


def fixture_html() -> str:
    return PAGE_FIXTURE.read_text(encoding="utf-8")


def rendered_fixture_html() -> str:
    return DOM_FIXTURE.read_text(encoding="utf-8")


def base_state() -> dict[str, Any]:
    value = initial_state(parse_document(fixture_html()))
    assert value is not None
    return copy.deepcopy(value)


def base_jsonld() -> list[Any]:
    return copy.deepcopy(list(iter_json_ld(parse_document(fixture_html()))))


def page_html(
    *,
    state: object = _DEFAULT,
    jsonld: object = _DEFAULT,
    raw_state: str | None = None,
) -> str:
    selected_state = base_state() if state is _DEFAULT else state
    selected_jsonld = base_jsonld() if jsonld is _DEFAULT else jsonld
    scripts: list[str] = []
    if raw_state is not None:
        scripts.append(f'<script id="is_script">{raw_state}</script>')
    elif selected_state is not None:
        scripts.append(
            '<script id="is_script">window.__INITIAL_STATE__ = '
            + json.dumps(selected_state, separators=(",", ":"))
            + ";</script>"
        )
    if selected_jsonld is not None:
        for record in selected_jsonld:  # type: ignore[union-attr]
            scripts.append(
                '<script type="application/ld+json">'
                + json.dumps(record, separators=(",", ":"))
                + "</script>"
            )
    return f"""<!doctype html><html><head><title>Sanitized product</title>
    <link rel="canonical" href="https://www.flipkart.com/sanitized/p/itmfixture?pid={FSN}">
    <meta property="og:url" content="https://www.flipkart.com/sanitized/p/itmfixture?pid={FSN}">
    {"".join(scripts)}</head><body></body></html>"""


def snapshot(html: str) -> PageSnapshot:
    return PageSnapshot(
        requested_fsn=FSN,
        request_url=f"https://www.flipkart.com/product/p/itme?pid={FSN}",
        final_url=f"https://www.flipkart.com/sanitized/p/itmfixture?pid={FSN}",
        status_code=200,
        html=html,
        elapsed_seconds=0.01,
        response_headers={"content-type": "text/html"},
    )


def verified_page(html: str | None = None) -> VerifiedProductPage:
    return verify_product_identity(snapshot(fixture_html() if html is None else html))


def active_widget(state: dict[str, Any]) -> dict[str, Any]:
    slots = state["multiWidgetState"]["widgetsData"]["slots"]
    for slot in slots:
        widget = slot["slotData"]["widget"]
        if widget.get("tracking", {}).get("productId") == FSN:
            return widget
    raise AssertionError("active fixture widget missing")


def entries(state: dict[str, Any]) -> list[dict[str, Any]]:
    return active_widget(state)["data"]["dlsData"]["multiMediaViewData_0"]["value"]


def counts(state: dict[str, Any]) -> dict[str, int]:
    return state["multiWidgetState"]["pageDataResponse"]["pageContext"]["fdpEventTracking"][
        "events"
    ]["psi"]["pas"]


def dynamic_url(entry: dict[str, Any]) -> str:
    return entry["value"]["image_0"]["value"]["selected"]["value"]["dynamicImageUrl"]


def set_dynamic_url(entry: dict[str, Any], url: str) -> None:
    entry["value"]["image_0"]["value"]["selected"]["value"]["dynamicImageUrl"] = url


def extractor(config: AppConfig | None = None) -> FlipkartGalleryExtractor:
    return FlipkartGalleryExtractor(config or AppConfig())


def test_embedded_state_extracts_only_owned_primary_images_and_rejects_youtube() -> None:
    result = extractor().extract(verified_page())

    assert result.complete
    assert result.strategy is ExtractionStrategy.EMBEDDED_STATE
    assert result.requested_fsn == result.active_fsn == FSN
    assert [item.gallery_index for item in result.accepted] == [0, 1, 2, 3]
    assert [item.media_type for item in result.accepted] == [MediaType.IMAGE] * 4
    assert all(item.verified_active_fsn == FSN for item in result.accepted)
    assert all("/image/832/832/sanitized-main-" in item.normalized_url for item in result.accepted)
    assert all(item.normalized_url.endswith("?q=70") for item in result.accepted)
    assert len(result.rejected) == 1
    assert result.rejected[0].gallery_index == 4
    assert result.rejected[0].media_type is MediaType.VIDEO
    assert result.rejected[0].rejection_reason == "explicit youtube gallery media"
    assert "youtube.com" in result.rejected[0].normalized_url
    assert "declared counts and exact canonical Product JSON-LD" in result.ownership_evidence


def test_owned_widget_excludes_any_explicit_non_image_media_type() -> None:
    state = base_state()
    entries(state)[4]["value"]["multiMediaItem_0"]["value"]["contentType"] = "HOSTED_VIDEO"

    result = extractor().extract(verified_page(page_html(state=state)))

    assert len(result.accepted) == 4
    assert len(result.rejected) == 1
    assert result.rejected[0].media_type is MediaType.VIDEO
    assert result.rejected[0].rejection_reason == "explicit hosted_video gallery media"


def test_review_recommendation_variant_and_other_child_distractors_are_excluded() -> None:
    html = fixture_html()
    assert "distractor-review.jpeg" in html
    assert "distractor-recommendation.jpeg" in html
    assert "distractor-variant.jpeg" in html
    assert "distractor-child.jpeg" in html

    result = extractor().extract(verified_page(html))
    all_output_urls = [item.normalized_url for item in (*result.accepted, *result.rejected)]

    assert len(result.accepted) == 4
    assert not any("distractor-" in url for url in all_output_urls)
    assert not any(CHILD_FSN in item.source_path for item in result.accepted)


def test_duplicate_state_urls_are_deduplicated_with_corroborating_counts_and_jsonld() -> None:
    state = base_state()
    records = base_jsonld()
    media_entries = entries(state)
    set_dynamic_url(media_entries[1], dynamic_url(media_entries[0]))
    counts(state)["imagesCount"] = 3
    records[0]["image"].pop(1)

    result = extractor().extract(verified_page(page_html(state=state, jsonld=records)))

    assert [item.gallery_index for item in result.accepted] == [0, 2, 3]
    assert len({item.normalized_url for item in result.accepted}) == 3
    assert len(result.rejected) == 1


@pytest.mark.parametrize(
    ("images_count", "videos_count"),
    [(5, 1), (4, 0), (3, 2)],
)
def test_declared_media_count_mismatch_is_partial_not_complete(
    images_count: int, videos_count: int
) -> None:
    state = base_state()
    counts(state).update(imagesCount=images_count, videosCount=videos_count)

    with pytest.raises(PipelineError, match="declared") as raised:
        extractor().extract(verified_page(page_html(state=state)))

    assert raised.value.code is ErrorCode.PARTIAL_GALLERY
    assert raised.value.stage is Stage.GALLERY
    assert not raised.value.retryable


def test_missing_declared_media_counts_is_partial() -> None:
    state = base_state()
    del state["multiWidgetState"]["pageDataResponse"]["pageContext"]["fdpEventTracking"]

    with pytest.raises(PipelineError) as raised:
        extractor().extract(verified_page(page_html(state=state)))
    assert raised.value.code is ErrorCode.PARTIAL_GALLERY


def test_other_child_fsn_on_an_active_entry_is_rejected_as_ambiguous_ownership() -> None:
    state = base_state()
    entries(state)[2]["value"]["multiMediaItem_0"]["action"]["tracking"]["productId"] = CHILD_FSN

    with pytest.raises(PipelineError, match="ownership") as raised:
        extractor().extract(verified_page(page_html(state=state)))

    assert raised.value.code is ErrorCode.GALLERY_AMBIGUOUS
    assert raised.value.image_index == 2


@pytest.mark.parametrize("field", ["index", "position"])
def test_noncontiguous_or_reordered_media_is_partial(field: str) -> None:
    state = base_state()
    item = entries(state)[2]["value"]["multiMediaItem_0"]
    if field == "index":
        item["value"]["index"] = 7
    else:
        item["action"]["tracking"]["position"] = "7"

    with pytest.raises(PipelineError, match="contiguous") as raised:
        extractor().extract(verified_page(page_html(state=state)))

    assert raised.value.code is ErrorCode.PARTIAL_GALLERY
    assert raised.value.image_index == 2


@pytest.mark.parametrize("mutation", ["hidden", "malformed"])
def test_hidden_or_malformed_widget_entry_is_partial(mutation: str) -> None:
    state = base_state()
    if mutation == "hidden":
        entries(state)[1]["visible"] = False
    else:
        entries(state)[1]["value"] = "not-an-object"

    with pytest.raises(PipelineError) as raised:
        extractor().extract(verified_page(page_html(state=state)))

    assert raised.value.code is ErrorCode.PARTIAL_GALLERY
    assert raised.value.image_index == 1


def test_video_url_without_explicit_video_metadata_is_never_accepted_as_an_image() -> None:
    state = base_state()
    records = base_jsonld()
    video_url = "https://rukminim1.flixcart.com/image/416/416/sanitized-clip.mp4"
    set_dynamic_url(entries(state)[0], video_url)
    records[0]["image"][0] = video_url

    with pytest.raises(PipelineError) as raised:
        extractor().extract(verified_page(page_html(state=state, jsonld=records)))

    assert raised.value.code is ErrorCode.GALLERY_AMBIGUOUS
    assert raised.value.image_index == 0


def test_two_active_multimedia_widgets_are_ambiguous() -> None:
    state = base_state()
    slots = state["multiWidgetState"]["widgetsData"]["slots"]
    slots.append(copy.deepcopy(slots[0]))

    with pytest.raises(PipelineError, match="found 2") as raised:
        extractor().extract(verified_page(page_html(state=state)))

    assert raised.value.code is ErrorCode.GALLERY_AMBIGUOUS


def test_missing_widget_metadata_does_not_authorize_page_wide_images() -> None:
    state = base_state()
    del active_widget(state)["viewType"]

    with pytest.raises(PipelineError) as raised:
        extractor().extract(verified_page(page_html(state=state)))

    assert raised.value.code is ErrorCode.GALLERY_NOT_FOUND


def test_matching_widget_with_no_ordered_media_is_not_found() -> None:
    state = base_state()
    active_widget(state)["data"]["dlsData"]["multiMediaViewData_0"]["value"] = []

    with pytest.raises(PipelineError) as raised:
        extractor().extract(verified_page(page_html(state=state)))

    assert raised.value.code is ErrorCode.GALLERY_NOT_FOUND


def test_state_gallery_requires_matching_product_jsonld_corroboration() -> None:
    state = base_state()

    with pytest.raises(PipelineError, match="JSON-LD") as raised:
        extractor().extract(verified_page(page_html(state=state, jsonld=[])))

    assert raised.value.code is ErrorCode.GALLERY_AMBIGUOUS


def test_multiple_active_jsonld_subsets_can_nonconflictingly_corroborate_owned_state() -> None:
    records = base_jsonld()
    subset = copy.deepcopy(records[0])
    subset["image"] = subset["image"][:-1]
    records.append(subset)

    result = extractor().extract(verified_page(page_html(jsonld=records)))

    assert result.complete
    assert len(result.accepted) == 4
    assert "subset corroboration" in result.ownership_evidence


def test_state_and_jsonld_image_order_mismatch_is_harmless() -> None:
    records = base_jsonld()
    records[0]["image"][1], records[0]["image"][2] = (
        records[0]["image"][2],
        records[0]["image"][1],
    )

    result = extractor().extract(verified_page(page_html(jsonld=records)))

    assert result.complete
    assert [item.gallery_index for item in result.accepted] == [0, 1, 2, 3]
    assert "exact canonical" in result.ownership_evidence


def test_state_and_jsonld_canonical_sets_ignore_host_dimensions_and_quality() -> None:
    records = base_jsonld()
    records[0]["image"] = [
        url.replace("rukminim1", "rukmini1")
        .replace("/416/416/", "/128/128/")
        .replace("?q=70", "?q=99")
        for url in reversed(records[0]["image"])
    ]

    result = extractor().extract(verified_page(page_html(jsonld=records)))

    assert result.complete
    assert len(result.accepted) == 4
    assert "exact canonical" in result.ownership_evidence


def test_jsonld_strict_subset_is_allowed_but_asset_outside_owned_state_is_partial() -> None:
    subset = base_jsonld()
    subset[0]["image"] = [subset[0]["image"][0], subset[0]["image"][2]]

    result = extractor().extract(verified_page(page_html(jsonld=subset)))

    assert result.complete
    assert len(result.accepted) == 4
    assert "subset corroboration" in result.ownership_evidence

    subset[0]["image"].append(
        "https://rukmini1.flixcart.com/image/416/416/outside-owned-gallery.jpeg?q=70"
    )
    with pytest.raises(PipelineError, match="outside the owned") as raised:
        extractor().extract(verified_page(page_html(jsonld=subset)))
    assert raised.value.code is ErrorCode.PARTIAL_GALLERY


def test_gallery_safety_limit_is_enforced_before_iteration() -> None:
    with pytest.raises(PipelineError) as raised:
        extractor(AppConfig(max_gallery_images=4)).extract(verified_page())

    assert raised.value.code is ErrorCode.IMAGE_LIMIT_EXCEEDED


def test_extraction_refuses_a_page_whose_active_fsn_does_not_equal_requested_fsn() -> None:
    page = replace(verified_page(), active_fsn=CHILD_FSN)

    with pytest.raises(PipelineError) as raised:
        extractor().extract(page)

    assert raised.value.code is ErrorCode.PRODUCT_ID_MISMATCH


def test_generic_network_product_record_cannot_claim_gallery_completeness() -> None:
    page = verified_page(page_html(state=None))
    image_1 = "https://rukminim1.flixcart.com/image/{@width}/{@height}/network-01.jpeg"
    image_2 = "https://rukminim1.flixcart.com/image/416/416/network-02.jpeg"
    network_json = (
        {
            "response": {
                "products": [
                    {
                        "@type": "Product",
                        "sku": FSN.lower(),
                        "image": [image_1, image_1, image_2],
                        "video": {"embedUrl": "https://www.youtube.com/embed/sanitized"},
                    },
                    {
                        "@type": "Product",
                        "sku": CHILD_FSN,
                        "image": [
                            "https://rukminim1.flixcart.com/image/416/416/distractor-child.jpeg"
                        ],
                    },
                ]
            }
        },
    )

    with pytest.raises(PipelineError) as raised:
        extractor().extract(page, network_json=network_json)

    assert raised.value.code is ErrorCode.GALLERY_NOT_FOUND


def test_network_product_subset_cannot_become_a_false_complete_gallery() -> None:
    page = verified_page(
        page_html(
            state=None,
            raw_state="window.__INITIAL_STATE__ = {this-is-not-json};",
        )
    )
    network = (
        {
            "@type": "Product",
            "sku": FSN,
            "image": ["https://rukminim1.flixcart.com/image/416/416/network-only.jpeg"],
        },
    )

    with pytest.raises(PipelineError) as raised:
        extractor().extract(page, network_json=network)

    assert raised.value.code is ErrorCode.GALLERY_NOT_FOUND


def test_authoritative_network_state_uses_the_full_gallery_invariants() -> None:
    page = verified_page(page_html(state=None))
    network = (base_state(),)

    result = extractor().extract(page, network_json=network)

    assert result.complete
    assert len(result.accepted) == 4
    assert len(result.rejected) == 1


def test_network_payload_with_only_another_child_fsn_is_not_a_gallery() -> None:
    page = verified_page(page_html(state=None))
    network = (
        {
            "@type": "Product",
            "sku": CHILD_FSN,
            "image": ["https://rukminim1.flixcart.com/image/416/416/child.jpeg"],
        },
    )

    with pytest.raises(PipelineError) as raised:
        extractor().extract(page, network_json=network)

    assert raised.value.code is ErrorCode.GALLERY_NOT_FOUND


def test_rendered_dom_without_independent_count_is_never_definitive() -> None:
    page = verified_page(page_html(state=None))
    rendered = rendered_fixture_html().replace(' data-image-count="4"', "")

    with pytest.raises(PipelineError) as raised:
        extractor().extract(page, rendered_html=rendered)

    assert raised.value.code is ErrorCode.PARTIAL_GALLERY


def test_rendered_dom_is_complete_only_with_owned_count_and_exact_jsonld_set() -> None:
    page = verified_page(page_html(state=None))

    result = extractor().extract(page, rendered_html=rendered_fixture_html())

    assert result.complete
    assert result.strategy is ExtractionStrategy.DOM_PRIMARY_GALLERY
    assert [item.gallery_index for item in result.accepted] == [0, 1, 2, 3]
    assert "explicit image count=4" in result.ownership_evidence
    assert "exact canonical Product JSON-LD set agreement" in result.ownership_evidence
    assert not any("distractor" in item.normalized_url for item in result.accepted)


def test_dom_fallback_requires_exact_active_fsn_boundary() -> None:
    page = verified_page(page_html(state=None))
    rendered = rendered_fixture_html().replace(f'data-fsn="{FSN}"', f'data-fsn="{CHILD_FSN}"')

    with pytest.raises(PipelineError) as raised:
        extractor().extract(page, rendered_html=rendered)

    assert raised.value.code is ErrorCode.GALLERY_NOT_FOUND


def test_multiple_active_dom_gallery_boundaries_are_ambiguous_and_not_scraped() -> None:
    page = verified_page(page_html(state=None))
    rendered = rendered_fixture_html()
    primary = rendered[
        rendered.index("<section data-primary-gallery") : rendered.index("</section>") + 10
    ]
    rendered = rendered.replace("</body>", primary + "</body>")

    with pytest.raises(PipelineError) as raised:
        extractor().extract(page, rendered_html=rendered)

    assert raised.value.code is ErrorCode.GALLERY_AMBIGUOUS


def test_dom_count_or_jsonld_set_disagreement_is_partial() -> None:
    page = verified_page(page_html(state=None))
    rendered = rendered_fixture_html().replace("sanitized-main-04.jpeg", "unexpected-main.jpeg")

    with pytest.raises(PipelineError) as raised:
        extractor().extract(page, rendered_html=rendered)

    assert raised.value.code is ErrorCode.PARTIAL_GALLERY

    wrong_count = rendered_fixture_html().replace('data-image-count="4"', 'data-image-count="5"')
    with pytest.raises(PipelineError) as raised:
        extractor().extract(page, rendered_html=wrong_count)
    assert raised.value.code is ErrorCode.PARTIAL_GALLERY


def test_dom_urls_and_count_without_jsonld_never_claim_completeness() -> None:
    page = verified_page(page_html(state=None, jsonld=[]))

    with pytest.raises(PipelineError) as raised:
        extractor().extract(page, rendered_html=rendered_fixture_html())

    assert raised.value.code is ErrorCode.GALLERY_AMBIGUOUS


def test_canonical_gallery_url_normalizes_dimensions_quality_and_fragment() -> None:
    assert (
        canonical_gallery_url(
            "https://rukminim1.flixcart.com/image/{@width}/{@height}/asset.jpeg?q={@quality}#x",
            832,
        )
        == "https://rukminim1.flixcart.com/image/832/832/asset.jpeg?q=70"
    )
    assert (
        canonical_gallery_url(
            "https://rukminim1.flixcart.com/image/128/128/asset.jpeg?format=webp#x",
            832,
        )
        == "https://rukminim1.flixcart.com/image/832/832/asset.jpeg?format=webp"
    )
