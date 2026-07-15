from __future__ import annotations

import asyncio
import hashlib
import json
from collections import deque
from collections.abc import Callable, Generator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest

from flipkart_ai_assisted.config import AppConfig
from flipkart_ai_assisted.models import (
    DownloadedImage,
    ErrorCode,
    ExtractionStrategy,
    GalleryExtraction,
    GalleryMedia,
    JobStatus,
    MediaType,
    PageSnapshot,
    PipelineError,
    Stage,
    VerifiedProductPage,
)
from flipkart_ai_assisted.ocr_detector import OCRDetectionResult
from flipkart_ai_assisted.pipeline import Pipeline
from flipkart_ai_assisted.state_store import StateStore

FSN = "FSN0001"


def _snapshot(fsn: str) -> PageSnapshot:
    url = f"https://www.flipkart.com/product/p/itme?pid={fsn}"
    product = json.dumps({"@context": "https://schema.org", "@type": "Product", "sku": fsn})
    return PageSnapshot(
        requested_fsn=fsn,
        request_url=url,
        final_url=url,
        status_code=200,
        html=f'<script type="application/ld+json">{product}</script>',
        elapsed_seconds=0.001,
        response_headers={"content-type": "text/html"},
    )


def _media(
    fsn: str,
    index: int,
    *,
    media_type: MediaType = MediaType.IMAGE,
    rejection_reason: str | None = None,
) -> GalleryMedia:
    if media_type is MediaType.VIDEO:
        url = f"https://video.example.invalid/{fsn}/{index}"
    else:
        url = f"https://rukminim1.flixcart.com/image/832/832/{fsn}-{index}.jpeg"
    return GalleryMedia(
        requested_fsn=fsn,
        verified_active_fsn=fsn,
        extraction_strategy=ExtractionStrategy.EMBEDDED_STATE,
        gallery_index=index,
        source_path=f"$.product.media[{index}]",
        original_url=url,
        normalized_url=url,
        media_type=media_type,
        acceptance_reason="" if rejection_reason else "owned primary gallery image",
        rejection_reason=rejection_reason,
    )


def _gallery(
    fsn: str,
    *,
    accepted_indices: tuple[int, ...] = (0,),
    rejected: tuple[GalleryMedia, ...] = (),
    complete: bool = True,
) -> GalleryExtraction:
    return GalleryExtraction(
        requested_fsn=fsn,
        active_fsn=fsn,
        strategy=ExtractionStrategy.EMBEDDED_STATE,
        accepted=tuple(_media(fsn, index) for index in accepted_indices),
        rejected=rejected,
        complete=complete,
        ownership_evidence=f"Product.sku={fsn}",
    )


def _detection(detected: bool, fingerprint: str) -> OCRDetectionResult:
    return OCRDetectionResult(
        detected=detected,
        confidence=100.0 if detected else 0.0,
        decision_reason="injected positive" if detected else "injected clean image",
        best_evidence=None,
        attempts=(),
        fingerprint=fingerprint,
        elapsed_seconds=0.001,
    )


class FakePageClient:
    def __init__(
        self,
        outcomes: list[PageSnapshot | BaseException] | None = None,
        *,
        delay_seconds: float = 0.0,
    ) -> None:
        self.outcomes = deque(outcomes or ())
        self.delay_seconds = delay_seconds
        self.calls: list[str] = []

    async def fetch(self, fsn: str) -> PageSnapshot:
        self.calls.append(fsn)
        if self.delay_seconds:
            await asyncio.sleep(self.delay_seconds)
        if not self.outcomes:
            return _snapshot(fsn)
        outcome = self.outcomes.popleft()
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeGalleryExtractor:
    def __init__(
        self,
        outcomes: list[GalleryExtraction | BaseException] | None = None,
        *,
        factory: Callable[[VerifiedProductPage], GalleryExtraction] | None = None,
    ) -> None:
        self.outcomes = deque(outcomes or ())
        self.factory = factory
        self.calls: list[tuple[str, dict[str, object]]] = []

    def extract(
        self,
        page: VerifiedProductPage,
        **kwargs: object,
    ) -> GalleryExtraction:
        self.calls.append((page.active_fsn, dict(kwargs)))
        if self.outcomes:
            outcome = self.outcomes.popleft()
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome
        if self.factory is None:
            raise AssertionError("No injected gallery result remains")
        return self.factory(page)


class FakeImageFetcher:
    def __init__(self, outcomes: list[bytes | BaseException] | None = None) -> None:
        self.outcomes = deque(outcomes or ())
        self.calls: list[GalleryMedia] = []

    async def fetch(self, media: GalleryMedia) -> DownloadedImage:
        self.calls.append(media)
        if self.outcomes:
            outcome = self.outcomes.popleft()
            if isinstance(outcome, BaseException):
                raise outcome
            content = outcome
        else:
            content = f"{media.requested_fsn}:{media.gallery_index}".encode()
        return DownloadedImage(
            media=media,
            content=content,
            content_type="image/jpeg",
            sha256=hashlib.sha256(content).hexdigest(),
            width=1600 if "/1600/1600/" in media.normalized_url else 832,
            height=1600 if "/1600/1600/" in media.normalized_url else 832,
            elapsed_seconds=0.001,
            decode_elapsed_seconds=0.001,
        )


class FakeDetector:
    def __init__(self, outcomes: list[bool | BaseException] | None = None) -> None:
        self.outcomes = deque(outcomes or ())
        self.fingerprint = "fake-detector-v1"
        self.calls: list[tuple[bytes, int, bytes | None]] = []

    def detect(
        self,
        content: bytes,
        *,
        image_index: int,
        high_resolution_image: bytes | None = None,
    ) -> OCRDetectionResult:
        self.calls.append((content, image_index, high_resolution_image))
        outcome: bool | BaseException = self.outcomes.popleft() if self.outcomes else False
        if isinstance(outcome, BaseException):
            raise outcome
        return _detection(outcome, self.fingerprint)


@dataclass(frozen=True, slots=True)
class FakeBrowserCapture:
    snapshot: PageSnapshot
    rendered_html: str
    network_json: tuple[Any, ...]
    elapsed_seconds: float = 0.001


class FakeBrowserFallback:
    def __init__(self, capture: FakeBrowserCapture | BaseException) -> None:
        self.result = capture
        self.calls: list[str] = []

    async def capture(self, fsn: str) -> FakeBrowserCapture:
        self.calls.append(fsn)
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


@pytest.fixture
def store(tmp_path: Path) -> Generator[StateStore, None, None]:
    with StateStore(tmp_path / "pipeline.db") as checkpoint:
        yield checkpoint


def _config(**overrides: object) -> AppConfig:
    defaults = AppConfig(
        page_concurrency=1,
        ocr_workers=1,
        retry_count=0,
        base_retry_delay_seconds=0.001,
        fsn_deadline_seconds=1.0,
        # Most unit tests isolate orchestration rather than the production
        # escalation policy. Matching sizes makes the high URL byte-identical;
        # dedicated regressions below exercise the two-resolution path.
        moderate_image_size=832,
        high_image_size=832,
    )
    return defaults.with_overrides(**overrides)


def _pipeline(
    store: StateStore,
    *,
    client: FakePageClient | None = None,
    fetcher: FakeImageFetcher | None = None,
    detector: FakeDetector | None = None,
    extractor: FakeGalleryExtractor | None = None,
    browser: FakeBrowserFallback | None = None,
    config: AppConfig | None = None,
) -> Pipeline:
    return Pipeline(
        config or _config(),
        store,
        client or FakePageClient(),  # type: ignore[arg-type]
        fetcher or FakeImageFetcher(),  # type: ignore[arg-type]
        detector or FakeDetector(),  # type: ignore[arg-type]
        gallery_extractor=extractor
        or FakeGalleryExtractor(factory=lambda page: _gallery(page.active_fsn)),  # type: ignore[arg-type]
        browser_fallback=browser,
    )


@pytest.mark.asyncio
async def test_first_positive_stops_before_any_later_gallery_image(store: StateStore) -> None:
    store.seed_jobs([FSN])
    fetcher = FakeImageFetcher()
    detector = FakeDetector([True])
    extractor = FakeGalleryExtractor(
        factory=lambda page: _gallery(page.active_fsn, accepted_indices=(0, 1, 2))
    )

    result = (
        await _pipeline(store, fetcher=fetcher, detector=detector, extractor=extractor).run(
            [FSN], max_attempts=1
        )
    ).fsns[0]

    assert result.status == JobStatus.YES.value
    assert result.definitive is True
    assert result.metrics["early_stop"] is True
    assert result.metrics["images_downloaded"] == 1
    assert result.metrics["images_ocr_processed"] == 1
    assert [item.gallery_index for item in fetcher.calls] == [0]
    assert [item[1] for item in detector.calls] == [0]
    assert [item.status for item in store.list_image_states(FSN)] == ["OCR_POSITIVE"]


@pytest.mark.asyncio
async def test_later_positive_returns_yes_and_stops_at_that_image(store: StateStore) -> None:
    store.seed_jobs([FSN])
    fetcher = FakeImageFetcher()
    detector = FakeDetector([False, True])
    extractor = FakeGalleryExtractor(
        factory=lambda page: _gallery(page.active_fsn, accepted_indices=(0, 1, 2))
    )

    result = (
        await _pipeline(store, fetcher=fetcher, detector=detector, extractor=extractor).run(
            [FSN], max_attempts=1
        )
    ).fsns[0]

    assert result.status == JobStatus.YES.value
    assert result.metrics["early_stop"] is True
    assert [item.gallery_index for item in fetcher.calls] == [0, 1]
    assert [item[1] for item in detector.calls] == [0, 1]
    assert [item.status for item in store.list_image_states(FSN)] == [
        "OCR_NEGATIVE",
        "OCR_POSITIVE",
    ]


@pytest.mark.asyncio
async def test_no_requires_every_distinct_accepted_image_to_be_clean(store: StateStore) -> None:
    store.seed_jobs([FSN])
    fetcher = FakeImageFetcher()
    detector = FakeDetector()
    extractor = FakeGalleryExtractor(
        factory=lambda page: _gallery(page.active_fsn, accepted_indices=(0, 1, 2))
    )

    result = (
        await _pipeline(store, fetcher=fetcher, detector=detector, extractor=extractor).run(
            [FSN], max_attempts=1
        )
    ).fsns[0]

    assert result.status == JobStatus.NO.value
    assert result.definitive is True
    assert result.metrics["early_stop"] is False
    assert result.metrics["images_downloaded"] == 3
    assert result.metrics["images_ocr_processed"] == 3
    assert [item[1] for item in detector.calls] == [0, 1, 2]
    assert {item.status for item in store.list_image_states(FSN)} == {"OCR_NEGATIVE"}


@pytest.mark.parametrize(
    ("failure_origin", "code", "stage", "retryable"),
    [
        ("download", ErrorCode.IMAGE_DOWNLOAD_TIMEOUT, Stage.IMAGE_DOWNLOAD, True),
        ("decode", ErrorCode.IMAGE_DECODE_FAILED, Stage.IMAGE_DECODE, False),
        ("ocr", ErrorCode.OCR_TIMEOUT, Stage.OCR, True),
    ],
)
@pytest.mark.asyncio
async def test_one_download_decode_or_ocr_failure_prevents_no(
    store: StateStore,
    failure_origin: str,
    code: ErrorCode,
    stage: Stage,
    retryable: bool,
) -> None:
    store.seed_jobs([FSN])
    failure = PipelineError(
        code,
        f"injected {failure_origin} failure",
        stage=stage,
        retryable=retryable,
        image_index=1,
    )
    if failure_origin == "ocr":
        fetcher = FakeImageFetcher()
        detector = FakeDetector([False, failure])
    else:
        fetcher = FakeImageFetcher([b"first clean image", failure])
        detector = FakeDetector([False])
    extractor = FakeGalleryExtractor(
        factory=lambda page: _gallery(page.active_fsn, accepted_indices=(0, 1))
    )

    result = (
        await _pipeline(store, fetcher=fetcher, detector=detector, extractor=extractor).run(
            [FSN], max_attempts=1
        )
    ).fsns[0]

    assert result.status != JobStatus.NO.value
    assert result.definitive is False
    assert result.error_code == code.value
    assert store.get_job(FSN).result is None  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_incomplete_gallery_is_partial_and_never_no(store: StateStore) -> None:
    store.seed_jobs([FSN])
    fetcher = FakeImageFetcher()
    detector = FakeDetector()
    extractor = FakeGalleryExtractor(
        factory=lambda page: _gallery(
            page.active_fsn,
            accepted_indices=(0, 1),
            complete=False,
        )
    )

    result = (
        await _pipeline(store, fetcher=fetcher, detector=detector, extractor=extractor).run(
            [FSN], max_attempts=1
        )
    ).fsns[0]

    assert result.status == JobStatus.PARTIAL.value
    assert result.definitive is False
    assert result.error_code == ErrorCode.PARTIAL_GALLERY.value
    assert fetcher.calls == []
    assert detector.calls == []


@pytest.mark.asyncio
async def test_complete_gallery_with_wrong_media_ownership_fails_closed(
    store: StateStore,
) -> None:
    store.seed_jobs([FSN])
    fetcher = FakeImageFetcher()
    detector = FakeDetector()
    wrong_media = replace(_media(FSN, 0), verified_active_fsn="OTHER0001")
    extractor = FakeGalleryExtractor(
        factory=lambda page: replace(_gallery(page.active_fsn), accepted=(wrong_media,))
    )

    result = (
        await _pipeline(store, fetcher=fetcher, detector=detector, extractor=extractor).run(
            [FSN], max_attempts=1
        )
    ).fsns[0]

    assert result.status == JobStatus.BLOCKED.value
    assert result.error_code == ErrorCode.GALLERY_AMBIGUOUS.value
    assert result.definitive is False
    assert fetcher.calls == []
    assert detector.calls == []


@pytest.mark.asyncio
async def test_fsn_deadline_is_partial_and_never_no(store: StateStore) -> None:
    store.seed_jobs([FSN])
    client = FakePageClient(delay_seconds=0.2)
    fetcher = FakeImageFetcher()
    detector = FakeDetector()
    extractor = FakeGalleryExtractor(factory=lambda page: _gallery(page.active_fsn))

    result = (
        await _pipeline(
            store,
            client=client,
            fetcher=fetcher,
            detector=detector,
            extractor=extractor,
            config=_config(fsn_deadline_seconds=0.02),
        ).run([FSN], max_attempts=1)
    ).fsns[0]

    assert result.status == JobStatus.PARTIAL.value
    assert result.definitive is False
    assert result.error_code == ErrorCode.FSN_DEADLINE_EXCEEDED.value
    assert extractor.calls == []
    assert fetcher.calls == []
    assert detector.calls == []


@pytest.mark.asyncio
async def test_video_recommendation_and_variant_rejections_are_never_ocr_inputs(
    store: StateStore,
) -> None:
    store.seed_jobs([FSN])
    rejected = (
        _media(
            FSN,
            1,
            media_type=MediaType.VIDEO,
            rejection_reason="explicit video gallery media",
        ),
        _media(FSN, 2, rejection_reason="recommendation outside primary gallery"),
        _media(FSN, 3, rejection_reason="other variant child FSN"),
    )
    extractor = FakeGalleryExtractor(
        factory=lambda page: _gallery(
            page.active_fsn,
            accepted_indices=(0, 4),
            rejected=rejected,
        )
    )
    fetcher = FakeImageFetcher()
    detector = FakeDetector()

    result = (
        await _pipeline(store, fetcher=fetcher, detector=detector, extractor=extractor).run(
            [FSN], max_attempts=1
        )
    ).fsns[0]

    assert result.status == JobStatus.NO.value
    assert result.metrics["images_discovered"] == 5
    assert result.metrics["images_accepted"] == 2
    assert result.metrics["images_rejected"] == 3
    assert [item.gallery_index for item in fetcher.calls] == [0, 4]
    assert [item[1] for item in detector.calls] == [0, 4]
    image_states = {item.image_index: item.status for item in store.list_image_states(FSN)}
    assert image_states == {
        0: "OCR_NEGATIVE",
        1: "REJECTED",
        2: "REJECTED",
        3: "REJECTED",
        4: "OCR_NEGATIVE",
    }


@pytest.mark.asyncio
async def test_duplicate_bytes_and_persistent_cache_reuse_one_ocr_decision(
    store: StateStore,
) -> None:
    fsns = ("FSN0001", "FSN0002")
    store.seed_jobs(fsns)
    extractor = FakeGalleryExtractor(
        factory=lambda page: _gallery(page.active_fsn, accepted_indices=(0, 1))
    )
    identical = b"byte-identical product image"
    fetcher = FakeImageFetcher([identical, identical, identical, identical])
    detector = FakeDetector([False])

    report = await _pipeline(
        store,
        fetcher=fetcher,
        detector=detector,
        extractor=extractor,
        config=_config(page_concurrency=1),
    ).run(fsns, max_attempts=1)

    assert [item.status for item in report.fsns] == [JobStatus.NO.value, JobStatus.NO.value]
    assert len(detector.calls) == 1
    assert report.fsns[0].metrics["images_ocr_processed"] == 1
    assert report.fsns[0].metrics["cache_hits"] == 1
    assert report.fsns[1].metrics["images_ocr_processed"] == 0
    assert report.fsns[1].metrics["cache_hits"] == 2
    assert [item.status for item in store.list_image_states(fsns[0])] == [
        "OCR_NEGATIVE",
        "OCR_CACHE_HIT",
    ]
    assert [item.status for item in store.list_image_states(fsns[1])] == [
        "OCR_CACHE_HIT",
        "OCR_CACHE_HIT",
    ]


@pytest.mark.asyncio
async def test_complete_moderate_miss_escalates_to_distinct_high_resolution_bytes(
    store: StateStore,
) -> None:
    store.seed_jobs([FSN])
    fetcher = FakeImageFetcher([b"moderate-832-miss", b"high-1600-positive"])
    detector = FakeDetector([False, True])

    result = (
        await _pipeline(
            store,
            fetcher=fetcher,
            detector=detector,
            config=_config(high_image_size=1600),
        ).run([FSN], max_attempts=1)
    ).fsns[0]

    assert result.status == JobStatus.YES.value
    assert len(fetcher.calls) == 2
    assert "/image/832/832/" in fetcher.calls[0].normalized_url
    assert "/image/1600/1600/" in fetcher.calls[1].normalized_url
    assert [call[0] for call in detector.calls] == [
        b"moderate-832-miss",
        b"high-1600-positive",
    ]
    assert result.metrics["high_resolution_fetches"] == 1
    assert result.metrics["images_ocr_processed"] == 2


@pytest.mark.asyncio
async def test_identical_moderate_bytes_do_not_skip_distinct_high_resolution_asset(
    store: StateStore,
) -> None:
    store.seed_jobs([FSN])
    extractor = FakeGalleryExtractor(
        factory=lambda page: _gallery(page.active_fsn, accepted_indices=(0, 1))
    )
    fetcher = FakeImageFetcher(
        [
            b"same-moderate-bytes",
            b"first-high-negative",
            b"same-moderate-bytes",
            b"second-high-positive",
        ]
    )
    detector = FakeDetector([False, False, True])

    result = (
        await _pipeline(
            store,
            fetcher=fetcher,
            detector=detector,
            extractor=extractor,
            config=_config(high_image_size=1600),
        ).run([FSN], max_attempts=1)
    ).fsns[0]

    assert result.status == JobStatus.YES.value
    assert len(fetcher.calls) == 4
    assert [call[0] for call in detector.calls] == [
        b"same-moderate-bytes",
        b"first-high-negative",
        b"second-high-positive",
    ]
    assert result.metrics["cache_hits"] == 1


@pytest.mark.asyncio
async def test_non_larger_negative_recheck_can_never_become_no(store: StateStore) -> None:
    store.seed_jobs([FSN])
    low_only = replace(
        _media(FSN, 0),
        original_url="https://rukminim1.flixcart.com/not-resizable/image.jpeg",
        normalized_url="https://rukminim1.flixcart.com/not-resizable/image.jpeg",
    )
    extractor = FakeGalleryExtractor(
        factory=lambda page: replace(_gallery(page.active_fsn), accepted=(low_only,))
    )
    detector = FakeDetector([False])

    result = (
        await _pipeline(
            store,
            detector=detector,
            extractor=extractor,
            config=_config(high_image_size=1600),
        ).run([FSN], max_attempts=1)
    ).fsns[0]

    assert result.status != JobStatus.NO.value
    assert result.error_code == ErrorCode.PARTIAL_GALLERY.value


@pytest.mark.asyncio
async def test_failed_high_resolution_recheck_can_never_become_no(store: StateStore) -> None:
    store.seed_jobs([FSN])
    failure = PipelineError(
        ErrorCode.IMAGE_DOWNLOAD_TIMEOUT,
        "injected high-resolution timeout",
        stage=Stage.IMAGE_DOWNLOAD,
        retryable=True,
        image_index=0,
    )
    fetcher = FakeImageFetcher([b"moderate-negative", failure])
    detector = FakeDetector([False])

    result = (
        await _pipeline(
            store,
            fetcher=fetcher,
            detector=detector,
            config=_config(high_image_size=1600),
        ).run([FSN], max_attempts=1)
    ).fsns[0]

    assert result.status == JobStatus.RETRYABLE_ERROR.value
    assert result.error_code == ErrorCode.IMAGE_DOWNLOAD_TIMEOUT.value
    assert result.definitive is False


@pytest.mark.asyncio
async def test_rerun_skips_definitive_job_without_repeating_side_effects(
    store: StateStore,
) -> None:
    store.seed_jobs([FSN])
    client = FakePageClient()
    extractor = FakeGalleryExtractor(factory=lambda page: _gallery(page.active_fsn))
    fetcher = FakeImageFetcher()
    detector = FakeDetector([True])
    pipeline = _pipeline(
        store,
        client=client,
        extractor=extractor,
        fetcher=fetcher,
        detector=detector,
    )

    first = (await pipeline.run([FSN], max_attempts=1)).fsns[0]
    second = (await pipeline.run([FSN], max_attempts=1)).fsns[0]

    assert first.status == second.status == JobStatus.YES.value
    assert first.skipped_existing is False
    assert second.skipped_existing is True
    assert second.attempts == 1
    assert client.calls == [FSN]
    assert len(extractor.calls) == len(fetcher.calls) == len(detector.calls) == 1


@pytest.mark.asyncio
async def test_retryable_failure_is_retried_then_committed_once_successful(
    store: StateStore,
) -> None:
    store.seed_jobs([FSN])
    page_timeout = PipelineError(
        ErrorCode.PAGE_TIMEOUT,
        "injected transient page timeout",
        stage=Stage.PAGE_FETCH,
        retryable=True,
    )
    client = FakePageClient([page_timeout])
    extractor = FakeGalleryExtractor(factory=lambda page: _gallery(page.active_fsn))
    fetcher = FakeImageFetcher()
    detector = FakeDetector([False])

    result = (
        await _pipeline(
            store,
            client=client,
            extractor=extractor,
            fetcher=fetcher,
            detector=detector,
            config=_config(retry_count=1),
        ).run([FSN], max_attempts=2)
    ).fsns[0]

    assert result.status == JobStatus.NO.value
    assert result.attempts == 2
    assert client.calls == [FSN, FSN]
    assert len(extractor.calls) == len(fetcher.calls) == len(detector.calls) == 1
    persisted = store.get_job(FSN)
    assert persisted is not None
    assert persisted.status is JobStatus.NO
    assert persisted.attempts == 2


@pytest.mark.parametrize("code", [ErrorCode.PAGE_TIMEOUT, ErrorCode.HTTP_5XX])
@pytest.mark.asyncio
async def test_request_transport_failure_uses_browser_capture_as_the_page_source(
    store: StateStore, code: ErrorCode
) -> None:
    store.seed_jobs([FSN])
    client = FakePageClient(
        [
            PipelineError(
                code,
                "injected request transport failure",
                stage=Stage.PAGE_FETCH,
                retryable=True,
            )
        ]
    )
    capture = FakeBrowserCapture(
        snapshot=_snapshot(FSN),
        rendered_html='<section data-primary-gallery="true"></section>',
        network_json=({"browser": "evidence"},),
    )
    browser = FakeBrowserFallback(capture)
    extractor = FakeGalleryExtractor(factory=lambda page: _gallery(page.active_fsn))

    result = (
        await _pipeline(
            store,
            client=client,
            browser=browser,
            extractor=extractor,
        ).run([FSN], max_attempts=1)
    ).fsns[0]

    assert result.status == JobStatus.NO.value
    assert client.calls == [FSN]
    assert browser.calls == [FSN]
    assert result.metrics["browser_fallback"] is True
    assert "browser" in result.metrics["stage_seconds"]
    assert extractor.calls == [
        (
            FSN,
            {
                "network_json": capture.network_json,
                "rendered_html": capture.rendered_html,
            },
        )
    ]


@pytest.mark.parametrize("code", [ErrorCode.HTTP_403, ErrorCode.HTTP_429])
@pytest.mark.asyncio
async def test_access_control_failures_never_invoke_browser_fallback(
    store: StateStore, code: ErrorCode
) -> None:
    store.seed_jobs([FSN])
    failure = PipelineError(
        code,
        "injected access-control response",
        stage=Stage.PAGE_FETCH,
        retryable=True,
    )
    browser = FakeBrowserFallback(
        FakeBrowserCapture(snapshot=_snapshot(FSN), rendered_html="", network_json=())
    )

    result = (
        await _pipeline(
            store,
            client=FakePageClient([failure]),
            browser=browser,
        ).run([FSN], max_attempts=1)
    ).fsns[0]

    assert result.status == JobStatus.RETRYABLE_ERROR.value
    assert result.error_code == code.value
    assert browser.calls == []
    assert result.metrics["browser_fallback"] is False


@pytest.mark.asyncio
async def test_failed_browser_launch_is_still_recorded_as_an_attempt(store: StateStore) -> None:
    store.seed_jobs([FSN])
    page_timeout = PipelineError(
        ErrorCode.PAGE_TIMEOUT,
        "injected request timeout",
        stage=Stage.PAGE_FETCH,
        retryable=True,
    )
    browser_crash = PipelineError(
        ErrorCode.BROWSER_CRASH,
        "injected browser crash",
        stage=Stage.BROWSER,
        retryable=True,
    )
    browser = FakeBrowserFallback(browser_crash)

    result = (
        await _pipeline(
            store,
            client=FakePageClient([page_timeout]),
            browser=browser,
        ).run([FSN], max_attempts=1)
    ).fsns[0]

    assert result.status == JobStatus.RETRYABLE_ERROR.value
    assert result.error_code == ErrorCode.BROWSER_CRASH.value
    assert browser.calls == [FSN]
    assert result.metrics["browser_fallback"] is True
    assert "browser" in result.metrics["stage_seconds"]


@pytest.mark.asyncio
async def test_retry_after_is_honored_when_longer_than_jittered_backoff(
    store: StateStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    store.seed_jobs([FSN])
    failure = PipelineError(
        ErrorCode.HTTP_429,
        "rate limited",
        stage=Stage.PAGE_FETCH,
        retryable=True,
        retry_after_seconds=0.25,
    )
    sleeps: list[float] = []

    async def record_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(asyncio, "sleep", record_sleep)
    result = (
        await _pipeline(
            store,
            client=FakePageClient([failure]),
            config=_config(retry_count=1),
        ).run([FSN], max_attempts=2)
    ).fsns[0]

    assert result.status == JobStatus.NO.value
    assert sleeps == [0.25]


@pytest.mark.asyncio
async def test_owned_browser_fallback_recovers_request_gallery_failure(
    store: StateStore,
) -> None:
    store.seed_jobs([FSN])
    extraction_failure = PipelineError(
        ErrorCode.GALLERY_NOT_FOUND,
        "request HTML omitted the owned gallery",
        stage=Stage.GALLERY,
        retryable=False,
    )
    extractor = FakeGalleryExtractor([extraction_failure, _gallery(FSN, accepted_indices=(0, 1))])
    capture = FakeBrowserCapture(
        snapshot=_snapshot(FSN),
        rendered_html='<div data-primary-gallery="true"></div>',
        network_json=({"@type": "Product", "sku": FSN},),
    )
    browser = FakeBrowserFallback(capture)
    detector = FakeDetector()

    result = (
        await _pipeline(
            store,
            detector=detector,
            extractor=extractor,
            browser=browser,
        ).run([FSN], max_attempts=1)
    ).fsns[0]

    assert result.status == JobStatus.NO.value
    assert result.metrics["browser_fallback"] is True
    assert browser.calls == [FSN]
    assert len(extractor.calls) == 2
    assert extractor.calls[0] == (
        FSN,
        {"network_json": (), "rendered_html": None},
    )
    assert extractor.calls[1] == (
        FSN,
        {
            "network_json": capture.network_json,
            "rendered_html": capture.rendered_html,
        },
    )
    assert [item[1] for item in detector.calls] == [0, 1]


@pytest.mark.asyncio
async def test_browser_fallback_recovers_missing_but_never_conflicting_identity(
    store: StateStore,
) -> None:
    store.seed_jobs([FSN])
    shell = replace(_snapshot(FSN), html="<html><body>client shell</body></html>")
    browser = FakeBrowserFallback(
        FakeBrowserCapture(snapshot=_snapshot(FSN), rendered_html="", network_json=())
    )
    extractor = FakeGalleryExtractor(factory=lambda page: _gallery(page.active_fsn))
    result = (
        await _pipeline(
            store,
            client=FakePageClient([shell]),
            browser=browser,
            extractor=extractor,
        ).run([FSN], max_attempts=1)
    ).fsns[0]

    assert result.status == JobStatus.NO.value
    assert result.metrics["browser_fallback"] is True
    assert browser.calls == [FSN]
    assert len(extractor.calls) == 1


@pytest.mark.asyncio
async def test_conflicting_identity_never_invokes_browser_fallback(store: StateStore) -> None:
    store.seed_jobs([FSN])
    conflicting_product = json.dumps({"@type": "Product", "sku": "OTHER999"})
    conflicting = replace(
        _snapshot(FSN),
        html=f'<script type="application/ld+json">{conflicting_product}</script>',
    )
    browser = FakeBrowserFallback(
        FakeBrowserCapture(snapshot=_snapshot(FSN), rendered_html="", network_json=())
    )

    result = (
        await _pipeline(
            store,
            client=FakePageClient([conflicting]),
            browser=browser,
        ).run([FSN], max_attempts=1)
    ).fsns[0]

    assert result.status == JobStatus.BLOCKED.value
    assert result.error_code == ErrorCode.PRODUCT_ID_MISMATCH.value
    assert browser.calls == []
