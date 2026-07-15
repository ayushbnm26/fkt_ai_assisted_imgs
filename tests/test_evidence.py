from __future__ import annotations

import csv
from io import BytesIO
from pathlib import Path

from PIL import Image

from flipkart_ai_assisted.config import AppConfig
from flipkart_ai_assisted.evidence import EvidenceRepository
from flipkart_ai_assisted.models import (
    DownloadedImage,
    ExtractionStrategy,
    GalleryMedia,
    MediaType,
)
from flipkart_ai_assisted.ocr_detector import OCRDetectionResult, OCREvidence

FSN = "MATEFGWNWFGUHRX2"


def _downloaded(*, width: int = 400, height: int = 300, sha256: str = "a" * 64) -> DownloadedImage:
    buffer = BytesIO()
    Image.new("RGB", (width, height), "white").save(buffer, format="PNG")
    content = buffer.getvalue()
    media = GalleryMedia(
        requested_fsn=FSN,
        verified_active_fsn=FSN,
        extraction_strategy=ExtractionStrategy.EMBEDDED_STATE,
        gallery_index=2,
        source_path="$.gallery[2]",
        normalized_url="https://rukminim1.flixcart.com/image/832/832/example.png",
        media_type=MediaType.IMAGE,
        acceptance_reason="owned gallery fixture",
    )
    return DownloadedImage(
        media=media,
        content=content,
        content_type="image/png",
        sha256=sha256,
        width=width,
        height=height,
        elapsed_seconds=0.01,
    )


def _result() -> OCRDetectionResult:
    evidence = OCREvidence(
        raw_text="Al assisted",
        normalized_text="aiassisted",
        similarity_score=100.0,
        tesseract_confidence=93.0,
        roi=(0.5, 0.8, 1.0, 1.0),
        roi_index=0,
        pixel_bounds=(200, 240, 396, 298),
        preprocessing_variant="grayscale_upscaled",
        image_index=2,
        elapsed_seconds=0.1,
        phrase_anchor_present=True,
        confirmation_attempt=False,
        source_width=400,
        source_height=300,
    )
    return OCRDetectionResult(
        detected=True,
        confidence=100.0,
        decision_reason="clear_normalized_phrase",
        best_evidence=evidence,
        attempts=(evidence,),
        fingerprint="detector-v-test",
        elapsed_seconds=0.1,
    )


def test_positive_retention_writes_only_crop_and_json_provenance(tmp_path: Path) -> None:
    repository = EvidenceRepository(AppConfig(artifact_dir=tmp_path / "artifacts"))
    payload = repository.retain_positive(FSN, _downloaded(), _result())

    crop = repository.root / str(payload["evidence_crop"])
    sidecar = crop.with_suffix(".json")
    assert crop.is_file()
    assert sidecar.is_file()
    assert payload["fsn"] == FSN
    assert payload["gallery_index"] == 2
    assert payload["image_sha256"] == "a" * 64
    assert payload["detector_fingerprint"] == "detector-v-test"
    assert not list(repository.positive_root.rglob("*.webp"))


def test_debug_review_pack_is_explicit_and_leaves_visual_labels_blank(tmp_path: Path) -> None:
    repository = EvidenceRepository(
        AppConfig(artifact_dir=tmp_path / "artifacts", debug_retain_images=True)
    )
    retained = repository.retain_review_image(FSN, _downloaded())
    artifacts = repository.finalize_review_pack({FSN: "Yes"})

    assert retained is not None and Path(retained).is_file()
    assert artifacts["review_page"].is_file()
    csv_text = artifacts["manual_validation"].read_text(encoding="utf-8")
    assert "Program Prediction,Visual Label,Reviewer Notes" in csv_text
    assert f"{FSN},2,Yes,,," in csv_text


def test_normal_run_does_not_retain_full_review_images(tmp_path: Path) -> None:
    repository = EvidenceRepository(AppConfig(artifact_dir=tmp_path / "artifacts"))
    assert repository.retain_review_image(FSN, _downloaded()) is None
    assert repository.finalize_review_pack({FSN: "Yes"}) == {}


def test_review_pack_replaces_moderate_variant_with_larger_current_asset(
    tmp_path: Path,
) -> None:
    repository = EvidenceRepository(
        AppConfig(artifact_dir=tmp_path / "artifacts", debug_retain_images=True)
    )
    repository.retain_review_image(FSN, _downloaded())
    repository.retain_review_image(
        FSN,
        _downloaded(width=800, height=600, sha256="b" * 64),
    )
    artifacts = repository.finalize_review_pack({FSN: "No"})

    with artifacts["manual_validation"].open(encoding="utf-8", newline="") as handle:
        rows = list(csv.DictReader(handle))
    assert len(rows) == 1
    assert rows[0]["Image SHA-256"] == "b" * 64
