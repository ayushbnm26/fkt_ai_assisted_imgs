from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pytest

from flipkart_ai_assisted.config import DEFAULT_ROIS, AppConfig
from flipkart_ai_assisted.models import ErrorCode, Stage
from flipkart_ai_assisted.ocr_detector import (
    PREPROCESSING_VARIANTS,
    OCRDetector,
    OCRImageDecodeError,
    OCRInvocation,
    OCRTimeoutError,
    TesseractNotFoundError,
    crop_by_ratio,
    discover_tesseract,
    make_preprocessing_variants,
    normalize_ocr_text,
    similarity_score,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
POSITIVE_SAMPLE = PROJECT_ROOT / "img.webp"


@dataclass
class SequenceRunner:
    texts: list[str]
    confidences: list[float | None] = field(default_factory=list)
    version: str = "test-tesseract-1"
    calls: list[tuple[tuple[int, ...], float]] = field(default_factory=list)

    def recognize(self, image: np.ndarray, *, timeout_seconds: float) -> OCRInvocation:
        self.calls.append((image.shape, timeout_seconds))
        call_index = len(self.calls) - 1
        text = self.texts[min(call_index, len(self.texts) - 1)]
        confidence = (
            self.confidences[min(call_index, len(self.confidences) - 1)]
            if self.confidences
            else 87.0
        )
        return OCRInvocation(text=text, confidence=confidence)


class TimeoutRunner:
    version = "timeout-runner-1"

    def recognize(self, image: np.ndarray, *, timeout_seconds: float) -> OCRInvocation:
        raise RuntimeError("Tesseract process timeout")


def white_image(width: int = 1000, height: int = 1000) -> np.ndarray:
    return np.full((height, width, 3), 255, dtype=np.uint8)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Al assisted", "aiassisted"),
        ("A1 assisted", "aiassisted"),
        ("A| assisted", "aiassisted"),
        ("A.I. assisted", "aiassisted"),
        ("ai-Assisted", "aiassisted"),
        ("  AI / ASSISTED  ", "aiassisted"),
    ],
)
def test_normalization_handles_observed_confusions_and_punctuation(raw: str, expected: str) -> None:
    assert normalize_ocr_text(raw) == expected
    assert similarity_score(raw) == 100.0


@pytest.mark.parametrize(
    "unrelated_text",
    [
        "assisted",
        "ASSISTED!!!",
        "human assisted design",
        "brain assisted",
        "AI unassisted",
        "assisted by artificial intelligence",
    ],
)
def test_assisted_without_ai_phrase_anchor_is_never_positive(unrelated_text: str) -> None:
    runner = SequenceRunner([unrelated_text])
    result = OCRDetector(runner=runner).detect(white_image())

    assert result.detected is False
    assert result.result == "No"
    assert result.decision_reason == "all_lower_right_attempts_completed_without_phrase"
    assert len(result.attempts) == len(DEFAULT_ROIS) * len(PREPROCESSING_VARIANTS)
    assert all(not attempt.phrase_anchor_present for attempt in result.attempts)


def test_punctuation_phrase_is_positive_and_stops_after_first_attempt() -> None:
    runner = SequenceRunner(["A.I. assisted"], confidences=[91.25])
    result = OCRDetector(runner=runner).detect(white_image(), image_index=7)

    assert result.detected is True
    assert result.decision_reason == "clear_normalized_phrase"
    assert len(result.attempts) == 1
    assert result.best_evidence is not None
    assert result.best_evidence.image_index == 7
    assert result.best_evidence.tesseract_confidence == 91.25
    assert result.best_evidence.roi == DEFAULT_ROIS[0]
    assert result.best_evidence.preprocessing_variant == "grayscale_upscaled"


def test_roi_order_and_preprocessing_preserve_notebook_behavior() -> None:
    image = white_image()
    crop, bounds = crop_by_ratio(image, DEFAULT_ROIS[0])
    variants = make_preprocessing_variants(crop, upscale_factor=4)

    assert bounds == (730, 935, 995, 995)
    assert crop.shape == (60, 265, 3)
    assert tuple(variants) == PREPROCESSING_VARIANTS
    assert all(value.shape == (240, 1060) for value in variants.values())


def test_detector_passes_configured_hard_timeout_to_every_invocation() -> None:
    config = AppConfig().with_overrides(ocr_timeout_seconds=1.75)
    runner = SequenceRunner([""])
    result = OCRDetector(config, runner=runner).detect(white_image())

    assert result.detected is False
    assert len(runner.calls) == 9
    assert {timeout for _, timeout in runner.calls} == {1.75}


def test_timeout_is_typed_unresolved_failure_not_negative_result() -> None:
    detector = OCRDetector(runner=TimeoutRunner())

    with pytest.raises(OCRTimeoutError) as raised:
        detector.detect(white_image(), image_index=4)

    assert raised.value.code is ErrorCode.OCR_TIMEOUT
    assert raised.value.stage is Stage.OCR
    assert raised.value.retryable is True
    assert raised.value.image_index == 4


def test_borderline_candidate_requires_higher_resolution_confirmation() -> None:
    # Nine base variants see a merely borderline phrase; the first higher-scale
    # confirmation then returns a clear phrase.
    runner = SequenceRunner(["AI assist"] * 9 + ["Al assisted"])
    result = OCRDetector(runner=runner).detect(white_image())

    assert result.detected is True
    assert result.borderline_rechecked is True
    assert result.decision_reason == "borderline_confirmed_at_higher_resolution"
    assert len(result.attempts) == 10
    assert result.attempts[-1].confirmation_attempt is True
    assert result.attempts[-1].preprocessing_variant.startswith("high_resolution_")


def test_repeated_weak_borderline_is_not_accepted_as_two_weak_matches() -> None:
    runner = SequenceRunner(["AI assist"])
    result = OCRDetector(runner=runner).detect(white_image())

    assert result.detected is False
    assert result.borderline_rechecked is True
    assert result.decision_reason == "borderline_not_independently_confirmed"
    assert len(result.attempts) == 12


def test_fingerprint_changes_when_semantic_ocr_configuration_changes() -> None:
    first = OCRDetector(runner=SequenceRunner([""]))
    changed = OCRDetector(
        AppConfig().with_overrides(ocr_match_threshold=91.0),
        runner=SequenceRunner([""]),
    )

    assert len(first.fingerprint) == 64
    assert first.fingerprint != changed.fingerprint


def test_corrupt_bytes_raise_decode_failure_instead_of_returning_no() -> None:
    detector = OCRDetector(runner=SequenceRunner([""]))

    with pytest.raises(OCRImageDecodeError) as raised:
        detector.detect(b"this is not an image", image_index=2)

    assert raised.value.code is ErrorCode.IMAGE_DECODE_FAILED
    assert raised.value.stage is Stage.IMAGE_DECODE
    assert raised.value.image_index == 2


def _installed_tesseract() -> Path:
    try:
        return discover_tesseract()
    except TesseractNotFoundError:
        pytest.skip("Local Tesseract installation is required for OCR integration tests")


@pytest.mark.slow
def test_supplied_local_webp_is_a_real_positive() -> None:
    executable = _installed_tesseract()
    assert POSITIVE_SAMPLE.is_file(), "The supplied positive img.webp fixture is missing"

    result = OCRDetector(tesseract_path=executable).detect(POSITIVE_SAMPLE, image_index=5)

    assert result.detected is True
    assert result.result == "Yes"
    assert result.best_evidence is not None
    assert result.best_evidence.normalized_text == "aiassisted"
    assert result.best_evidence.raw_text.casefold() in {"ai assisted", "al assisted", "a1 assisted"}
    assert result.best_evidence.similarity_score == 100.0
    assert result.best_evidence.tesseract_confidence is not None
    assert result.best_evidence.roi_index == 0
    assert result.best_evidence.preprocessing_variant == "grayscale_upscaled"
    assert result.best_evidence.elapsed_seconds > 0
    assert result.elapsed_seconds >= result.best_evidence.elapsed_seconds


@pytest.mark.slow
def test_synthetic_blank_image_is_a_real_tesseract_negative() -> None:
    executable = _installed_tesseract()
    result = OCRDetector(tesseract_path=executable).detect(white_image(800, 800))

    assert result.detected is False
    assert result.decision_reason == "all_lower_right_attempts_completed_without_phrase"
    assert len(result.attempts) == 9
    # PSM 7 may hallucinate tiny tokens (for example ``Be``) on a featureless
    # line; the conservative phrase anchor must still reject every attempt.
    assert all(not attempt.phrase_anchor_present for attempt in result.attempts)
