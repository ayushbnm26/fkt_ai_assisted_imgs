"""Minimal, atomic image evidence retention and opt-in review-pack generation.

Normal runs retain only a small crop for confirmed positives.  Full accepted
gallery images are retained only when ``debug_retain_images`` is explicitly
enabled for a bounded validation run.
"""

from __future__ import annotations

import csv
import html
import io
import json
import os
import re
import threading
from collections.abc import Mapping
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from PIL import Image, UnidentifiedImageError

from .config import AppConfig
from .models import DownloadedImage, ErrorCode, PipelineError, Stage
from .ocr_detector import OCRDetectionResult

_SAFE_NAME = re.compile(r"[^A-Za-z0-9_.-]+")


def _atomic_bytes(path: Path, content: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w+b", prefix=f".{path.name}.", suffix=".tmp", dir=path.parent, delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _atomic_text(path: Path, value: str) -> None:
    _atomic_bytes(path, value.encode("utf-8"))


def _safe(value: str) -> str:
    return _SAFE_NAME.sub("_", value)[:96] or "unknown"


class EvidenceRepository:
    """Failure-isolated persistence boundary for positive and review evidence."""

    def __init__(self, config: AppConfig) -> None:
        self.config = config
        self.root = config.artifact_dir.expanduser().resolve()
        self.positive_root = self.root / "positive_evidence"
        self.review_root = self.root / "manual_review"
        self._manifest_path = self.review_root / "accepted_images.jsonl"
        self._lock = threading.RLock()
        self._review_records: list[dict[str, Any]] = []

    def retain_review_image(self, fsn: str, downloaded: DownloadedImage) -> str | None:
        """Retain one accepted full image only for an explicit bounded review run."""

        if not self.config.debug_retain_images:
            return None
        suffix = {
            "image/jpeg": ".jpg",
            "image/png": ".png",
            "image/webp": ".webp",
        }.get(downloaded.content_type, ".img")
        relative = Path(_safe(fsn)) / (
            f"gallery_{downloaded.media.gallery_index:03d}_{downloaded.sha256[:16]}{suffix}"
        )
        destination = self.review_root / "images" / relative
        record = {
            "fsn": fsn,
            "gallery_index": downloaded.media.gallery_index,
            "image_sha256": downloaded.sha256,
            "width": downloaded.width,
            "height": downloaded.height,
            "normalized_url": downloaded.media.normalized_url,
            "path": str(Path("images") / relative).replace("\\", "/"),
        }
        try:
            with self._lock:
                existing_index = next(
                    (
                        index
                        for index, item in enumerate(self._review_records)
                        if item["fsn"] == fsn
                        and item["gallery_index"] == downloaded.media.gallery_index
                    ),
                    None,
                )
                if existing_index is not None:
                    existing = self._review_records[existing_index]
                    if int(existing["width"]) * int(existing["height"]) >= (
                        downloaded.width * downloaded.height
                    ):
                        return str(self.review_root / str(existing["path"]))
                _atomic_bytes(destination, downloaded.content)
                if existing_index is None:
                    self._review_records.append(record)
                else:
                    self._review_records[existing_index] = record
                self._rewrite_review_manifest()
        except OSError as exc:
            raise PipelineError(
                ErrorCode.EVIDENCE_RETENTION_FAILED,
                f"Could not retain bounded review image: {exc}",
                stage=Stage.PERSISTENCE,
                retryable=True,
                image_index=downloaded.media.gallery_index,
            ) from exc
        return str(destination)

    def retain_positive(
        self,
        fsn: str,
        downloaded: DownloadedImage,
        result: OCRDetectionResult | None,
        *,
        detector_evidence: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Persist a padded evidence crop and complete machine-readable provenance."""

        evidence = None if result is None else result.best_evidence
        if evidence is None and detector_evidence is not None:
            candidate = detector_evidence.get("best_evidence")
            bounds_value = candidate.get("pixel_bounds") if isinstance(candidate, Mapping) else None
        else:
            bounds_value = None if evidence is None else evidence.pixel_bounds
        if not isinstance(bounds_value, (list, tuple)) or len(bounds_value) != 4:
            raise PipelineError(
                ErrorCode.EVIDENCE_RETENTION_FAILED,
                "A confirmed positive did not contain usable crop coordinates",
                stage=Stage.PERSISTENCE,
                retryable=True,
                image_index=downloaded.media.gallery_index,
            )
        try:
            x1, y1, x2, y2 = (int(value) for value in bounds_value)
            with Image.open(io.BytesIO(downloaded.content)) as image:
                image.load()
                width, height = image.size
                pad_x = max(8, int((x2 - x1) * 0.08))
                pad_y = max(8, int((y2 - y1) * 0.25))
                padded = (
                    max(0, x1 - pad_x),
                    max(0, y1 - pad_y),
                    min(width, x2 + pad_x),
                    min(height, y2 + pad_y),
                )
                crop = image.convert("RGB").crop(padded)
                buffer = io.BytesIO()
                crop.save(buffer, format="PNG", optimize=True)
        except (OSError, ValueError, TypeError, UnidentifiedImageError) as exc:
            raise PipelineError(
                ErrorCode.EVIDENCE_RETENTION_FAILED,
                f"Could not create positive evidence crop: {type(exc).__name__}",
                stage=Stage.PERSISTENCE,
                retryable=True,
                image_index=downloaded.media.gallery_index,
            ) from exc

        stem = f"gallery_{downloaded.media.gallery_index:03d}_{downloaded.sha256[:16]}"
        directory = self.positive_root / _safe(fsn)
        crop_path = directory / f"{stem}.png"
        json_path = directory / f"{stem}.json"
        detector_payload = (
            result.to_dict(include_attempts=True)
            if result is not None
            else dict(detector_evidence or {})
        )
        detector_fingerprint = (
            result.fingerprint
            if result is not None
            else str(detector_payload.get("fingerprint", ""))
        )
        payload: dict[str, Any] = {
            "fsn": fsn,
            "gallery_index": downloaded.media.gallery_index,
            "normalized_image_identity": downloaded.media.normalized_url,
            "image_sha256": downloaded.sha256,
            "source_width": downloaded.width,
            "source_height": downloaded.height,
            "crop_coordinates": list(padded),
            "detector_fingerprint": detector_fingerprint,
            "detector": detector_payload,
            "evidence_crop": str(crop_path.relative_to(self.root)).replace("\\", "/"),
            "retention_days": self.config.positive_evidence_retention_days,
        }
        if detector_evidence is not None:
            payload["cached_detector_evidence"] = dict(detector_evidence)
        try:
            with self._lock:
                _atomic_bytes(crop_path, buffer.getvalue())
                _atomic_text(json_path, json.dumps(payload, indent=2, sort_keys=True) + "\n")
        except OSError as exc:
            raise PipelineError(
                ErrorCode.EVIDENCE_RETENTION_FAILED,
                f"Could not persist positive evidence: {exc}",
                stage=Stage.PERSISTENCE,
                retryable=True,
                image_index=downloaded.media.gallery_index,
            ) from exc
        return payload

    def _rewrite_review_manifest(self) -> None:
        content = "".join(
            json.dumps(item, sort_keys=True, separators=(",", ":")) + "\n"
            for item in self._review_records
        )
        _atomic_text(self._manifest_path, content)

    def finalize_review_pack(self, predictions: Mapping[str, str]) -> dict[str, Path]:
        """Create an image review page and blank-labelled CSV without inventing labels."""

        if not self.config.debug_retain_images:
            return {}
        with self._lock:
            records = list(self._review_records)
        self.review_root.mkdir(parents=True, exist_ok=True)
        csv_path = self.root / "manual_validation.csv"
        temporary = csv_path.with_name(f".{csv_path.name}.tmp")
        with temporary.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.writer(handle, lineterminator="\n")
            writer.writerow(
                [
                    "FSN",
                    "Gallery Index",
                    "Program Prediction",
                    "Visual Label",
                    "Reviewer Notes",
                    "Image SHA-256",
                    "Review Image",
                ]
            )
            for item in records:
                writer.writerow(
                    [
                        item["fsn"],
                        item["gallery_index"],
                        predictions.get(str(item["fsn"]), "Can't Confirm"),
                        "",
                        "",
                        item["image_sha256"],
                        item["path"],
                    ]
                )
        os.replace(temporary, csv_path)

        cards = []
        for item in records:
            fsn = str(item["fsn"])
            cards.append(
                "<article><h2>{fsn} · gallery {index}</h2>"
                "<p>Prediction: {prediction}<br>SHA-256: <code>{sha}</code></p>"
                '<img loading="lazy" src="{path}" alt="{fsn} gallery {index}"></article>'.format(
                    fsn=html.escape(fsn),
                    index=int(item["gallery_index"]),
                    prediction=html.escape(predictions.get(fsn, "Can't Confirm")),
                    sha=html.escape(str(item["image_sha256"])),
                    path=html.escape(str(item["path"])),
                )
            )
        page = """<!doctype html><html><head><meta charset="utf-8">
<title>Accepted Flipkart gallery review</title><style>
body{font:14px system-ui;margin:24px;background:#f4f5f7}main{display:grid;grid-template-columns:repeat(auto-fit,minmax(320px,1fr));gap:18px}
article{background:white;padding:14px;border-radius:8px;box-shadow:0 1px 5px #bbb}img{display:block;max-width:100%;max-height:520px;margin:auto}code{word-break:break-all}
</style></head><body><h1>Accepted current gallery images</h1><p>Visual labels are intentionally blank in manual_validation.csv.</p><main>"""
        page += "".join(cards) + "</main></body></html>\n"
        page_path = self.review_root / "index.html"
        _atomic_text(page_path, page)
        return {"manual_validation": csv_path, "review_page": page_path}


__all__ = ["EvidenceRepository"]
