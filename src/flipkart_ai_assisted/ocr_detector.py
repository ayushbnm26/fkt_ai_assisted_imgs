"""Conservative, lower-right OCR detector for the ``AI assisted`` watermark.

The ROI order and preprocessing variants in this module intentionally mirror
the supplied ``calc.ipynb``.  The notebook demonstrated that its narrowest ROI
and grayscale/upscale path reads the supplied sample as ``Al assisted``.  The
production decision rule is deliberately stricter: seeing ``assisted`` without
an adjacent, AI-like prefix can never produce a positive result.

Tesseract is invoked with its subprocess timeout for every attempt.  A timeout
or OCR failure is raised as a typed :class:`~flipkart_ai_assisted.models.PipelineError`;
it is never represented by a negative detection, which protects the pipeline's
"errors must not become No" invariant.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import re
import shutil
import subprocess
import time
import unicodedata
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Protocol, TypeAlias

import cv2
import numpy as np
import pytesseract

from .config import AppConfig
from .models import ErrorCode, PipelineError, Stage

TARGET_TEXT = "AI assisted"
DETECTOR_VERSION = "2.3.0"
PREPROCESSING_VERSION = "notebook-roi-v1"
TESSERACT_CONFIG = "--oem 3 --psm 7"
PREPROCESSING_VARIANTS = ("grayscale_upscaled", "clahe", "otsu")

RatioROI: TypeAlias = tuple[float, float, float, float]
PixelBounds: TypeAlias = tuple[int, int, int, int]
ImageInput: TypeAlias = (
    str | os.PathLike[str] | bytes | bytearray | memoryview | np.ndarray[Any, Any]
)


class OCRDetectorError(PipelineError):
    """Base class for failures that leave an image unresolved."""


class TesseractNotFoundError(OCRDetectorError):
    """Raised when no usable Tesseract executable can be discovered."""

    def __init__(self, message: str) -> None:
        super().__init__(
            ErrorCode.OCR_FAILED,
            message,
            stage=Stage.OCR,
            retryable=False,
        )


class OCRTimeoutError(OCRDetectorError):
    """A hard Tesseract subprocess timeout; callers must not emit ``No``."""

    def __init__(self, message: str, *, image_index: int | None = None) -> None:
        super().__init__(
            ErrorCode.OCR_TIMEOUT,
            message,
            stage=Stage.OCR,
            retryable=True,
            image_index=image_index,
        )


class OCRProcessingError(OCRDetectorError):
    """Tesseract or preprocessing failed before a complete decision."""

    def __init__(self, message: str, *, image_index: int | None = None) -> None:
        super().__init__(
            ErrorCode.OCR_FAILED,
            message,
            stage=Stage.OCR,
            retryable=True,
            image_index=image_index,
        )


class OCRImageDecodeError(OCRDetectorError):
    """The supplied path/bytes did not decode into a usable image."""

    def __init__(self, message: str, *, image_index: int | None = None) -> None:
        super().__init__(
            ErrorCode.IMAGE_DECODE_FAILED,
            message,
            stage=Stage.IMAGE_DECODE,
            retryable=False,
            image_index=image_index,
        )


@dataclass(frozen=True, slots=True)
class OCRInvocation:
    """Raw result of one bounded Tesseract invocation."""

    text: str
    confidence: float | None


@dataclass(frozen=True, slots=True)
class OCREvidence:
    """Auditable evidence from one ROI/preprocessing attempt."""

    raw_text: str
    normalized_text: str
    similarity_score: float
    tesseract_confidence: float | None
    roi: RatioROI
    roi_index: int
    pixel_bounds: PixelBounds
    preprocessing_variant: str
    image_index: int
    elapsed_seconds: float
    phrase_anchor_present: bool
    confirmation_attempt: bool
    source_width: int
    source_height: int

    def to_dict(self) -> dict[str, Any]:
        """Return JSON-safe evidence for checkpointing and structured logs."""

        return asdict(self)


@dataclass(frozen=True, slots=True)
class OCRDetectionResult:
    """Complete detector decision for one successfully decoded image."""

    detected: bool
    confidence: float
    decision_reason: str
    best_evidence: OCREvidence | None
    attempts: tuple[OCREvidence, ...]
    fingerprint: str
    elapsed_seconds: float
    borderline_rechecked: bool = False

    @property
    def result(self) -> str:
        """Notebook-compatible label; failures are exceptions, never ``No``."""

        return "Yes" if self.detected else "No"

    @property
    def evidence(self) -> OCREvidence | None:
        """Convenient alias used by pipeline integrations."""

        return self.best_evidence

    def to_dict(self, *, include_attempts: bool = True) -> dict[str, Any]:
        """Return a stable, serializable representation for audit storage."""

        value: dict[str, Any] = {
            "detected": self.detected,
            "result": self.result,
            "confidence": self.confidence,
            "decision_reason": self.decision_reason,
            "best_evidence": (
                self.best_evidence.to_dict() if self.best_evidence is not None else None
            ),
            "fingerprint": self.fingerprint,
            "elapsed_seconds": self.elapsed_seconds,
            "borderline_rechecked": self.borderline_rechecked,
        }
        if include_attempts:
            value["attempts"] = [attempt.to_dict() for attempt in self.attempts]
        return value


class OCRRunner(Protocol):
    """Narrow injection point that makes timeout/decision tests deterministic."""

    @property
    def version(self) -> str:
        """Return the OCR engine version included in cache fingerprints."""
        ...

    def recognize(self, image: np.ndarray[Any, Any], *, timeout_seconds: float) -> OCRInvocation:
        """OCR one already-preprocessed, single-line image."""
        ...


def _candidate_tesseract_paths() -> tuple[Path, ...]:
    """Return conventional Windows paths in deterministic search order."""

    candidates: list[Path] = []
    for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)"):
        root = os.environ.get(variable)
        if root:
            candidates.append(Path(root) / "Tesseract-OCR" / "tesseract.exe")

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "Tesseract-OCR" / "tesseract.exe")

    # Keep literal defaults as a fallback because service accounts do not
    # always inherit ProgramFiles environment variables on Windows.
    candidates.extend(
        (
            Path(r"C:\Program Files\Tesseract-OCR\tesseract.exe"),
            Path(r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe"),
            Path.home() / "AppData" / "Local" / "Programs" / "Tesseract-OCR" / "tesseract.exe",
        )
    )
    return tuple(candidates)


def discover_tesseract(executable: str | os.PathLike[str] | None = None) -> Path:
    """Locate Tesseract, honoring an explicit path and Windows conventions.

    ``TESSERACT_CMD`` and ``TESSERACT_PATH`` are supported operator overrides.
    An invalid explicit/ environment override fails fast instead of silently
    selecting another installation with potentially different trained data.
    """

    override = executable
    if override is None:
        override = os.environ.get("TESSERACT_CMD") or os.environ.get("TESSERACT_PATH")
    if override is not None:
        path = Path(override).expanduser()
        if path.is_dir():
            path /= "tesseract.exe" if os.name == "nt" else "tesseract"
        if path.is_file():
            return path.resolve()
        raise TesseractNotFoundError(f"Configured Tesseract executable does not exist: {path}")

    candidates: list[Path] = []
    on_path = shutil.which("tesseract")
    if on_path:
        candidates.append(Path(on_path))
    candidates.extend(_candidate_tesseract_paths())

    seen: set[str] = set()
    for candidate in candidates:
        key = os.path.normcase(str(candidate.resolve(strict=False)))
        if key in seen:
            continue
        seen.add(key)
        if candidate.is_file():
            return candidate.resolve()

    raise TesseractNotFoundError(
        "Tesseract OCR was not found on PATH or in the conventional Windows "
        "installation directories. Set TESSERACT_CMD to tesseract.exe."
    )


def _file_sha256(path: Path) -> str | None:
    """Hash a small runtime dependency when it is readable.

    Fingerprint enrichment must never make an otherwise usable OCR installation
    fail merely because provenance metadata is inaccessible.  The detector
    version still invalidates semantic code changes when a hash is unavailable.
    """

    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            while chunk := handle.read(1024 * 1024):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _traineddata_candidates(executable: Path, list_languages_output: str) -> tuple[Path, ...]:
    """Locate the effective English traineddata through documented runtime hints."""

    directories: list[Path] = []
    prefix = os.environ.get("TESSDATA_PREFIX")
    if prefix:
        configured = Path(prefix).expanduser()
        directories.extend((configured, configured / "tessdata"))

    marker = "List of available languages in "
    for line in list_languages_output.splitlines():
        if marker not in line:
            continue
        location = line.split(marker, 1)[1].strip()
        if " (" in location:
            location = location.rsplit(" (", 1)[0]
        location = location.strip().strip('"').strip("'")
        if location:
            directories.append(Path(location))

    # This is the standard Windows layout and a useful portable fallback for
    # self-contained installations.
    directories.append(executable.parent / "tessdata")

    candidates: list[Path] = []
    seen: set[str] = set()
    for directory in directories:
        candidate = directory / "eng.traineddata"
        key = os.path.normcase(str(candidate.resolve(strict=False)))
        if key not in seen:
            seen.add(key)
            candidates.append(candidate)
    return tuple(candidates)


class TesseractRunner:
    """Pytesseract adapter returning text plus token confidence in one call."""

    def __init__(self, executable: str | os.PathLike[str] | None = None) -> None:
        self.executable = discover_tesseract(executable)
        # Pytesseract exposes this command as process-global state.  Every
        # production detector uses the same configured executable, and setting
        # it once avoids mutating PATH or weakening TLS/process boundaries.
        pytesseract.pytesseract.tesseract_cmd = str(self.executable)
        try:
            creation_flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            completed = subprocess.run(
                [str(self.executable), "--version"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5.0,
                check=False,
                creationflags=creation_flags,
            )
            output = completed.stdout or completed.stderr
            if completed.returncode != 0 or not output.strip():
                raise RuntimeError(f"version command exited {completed.returncode}")
            version_line = output.splitlines()[0].strip()
            version_match = re.fullmatch(r"tesseract\s+v?(.+)", version_line, re.I)
            self._version = version_match.group(1) if version_match else version_line
            self._version_output_sha256 = hashlib.sha256(
                output.encode("utf-8", errors="replace")
            ).hexdigest()
        except (OSError, RuntimeError, subprocess.TimeoutExpired) as exc:
            raise OCRProcessingError(f"Could not query Tesseract version: {exc}") from exc

        list_languages_output = ""
        try:
            completed = subprocess.run(
                [str(self.executable), "--list-langs"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5.0,
                check=False,
                creationflags=creation_flags,
            )
            list_languages_output = (completed.stdout or "") + (completed.stderr or "")
        except (OSError, subprocess.TimeoutExpired):
            # OCR invocation remains the authority on whether language data is
            # usable; missing optional provenance must not fabricate a failure.
            pass

        traineddata_hash: str | None = None
        for candidate in _traineddata_candidates(self.executable, list_languages_output):
            if candidate.is_file():
                traineddata_hash = _file_sha256(candidate)
                if traineddata_hash is not None:
                    break
        self._provenance = {
            "executable_sha256": _file_sha256(self.executable) or "unavailable",
            "version_output_sha256": self._version_output_sha256,
            "eng_traineddata_sha256": traineddata_hash or "unavailable",
            "languages_output_sha256": (
                hashlib.sha256(list_languages_output.encode("utf-8")).hexdigest()
                if list_languages_output
                else "unavailable"
            ),
        }

    @property
    def version(self) -> str:
        return self._version

    @property
    def provenance(self) -> dict[str, str]:
        """Return immutable-by-copy runtime identities used for cache invalidation."""

        return dict(self._provenance)

    def recognize(self, image: np.ndarray[Any, Any], *, timeout_seconds: float) -> OCRInvocation:
        try:
            data = pytesseract.image_to_data(
                image,
                config=TESSERACT_CONFIG,
                timeout=timeout_seconds,
                output_type=pytesseract.Output.DICT,
            )
        except RuntimeError as exc:
            # Pytesseract raises RuntimeError after killing a timed-out child.
            if "timeout" in str(exc).casefold():
                raise OCRTimeoutError(
                    f"Tesseract exceeded the {timeout_seconds:.3g}s hard timeout"
                ) from exc
            raise OCRProcessingError(f"Tesseract invocation failed: {exc}") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise OCRProcessingError(f"Tesseract invocation failed: {exc}") from exc

        tokens: list[str] = []
        confidences: list[float] = []
        for token, raw_confidence in zip(data.get("text", ()), data.get("conf", ()), strict=False):
            token = str(token).strip()
            if not token:
                continue
            tokens.append(token)
            try:
                confidence = float(raw_confidence)
            except (TypeError, ValueError):
                continue
            if math.isfinite(confidence) and confidence >= 0:
                confidences.append(confidence)

        mean_confidence = round(sum(confidences) / len(confidences), 2) if confidences else None
        return OCRInvocation(text=" ".join(tokens), confidence=mean_confidence)


def normalize_ocr_text(text: str) -> str:
    """Normalize punctuation/case and measured OCR confusions deterministically.

    The substitutions preserve the notebook's successful ``Al assisted`` ->
    ``aiassisted`` behavior.  Normalization alone does *not* decide a match;
    the decision layer separately requires an AI phrase anchor.
    """

    decomposed = unicodedata.normalize("NFKD", str(text)).casefold()
    substitutions = str.maketrans(
        {
            "1": "i",
            "l": "i",
            "|": "i",
            "!": "i",
            "0": "o",
            "5": "s",
        }
    )
    normalized = decomposed.translate(substitutions)
    return re.sub(r"[^a-z]", "", normalized)


def similarity_score(text: str, target: str = TARGET_TEXT) -> float:
    """Return the notebook-compatible normalized SequenceMatcher score."""

    normalized_text = normalize_ocr_text(text)
    normalized_target = normalize_ocr_text(target)
    if not normalized_text:
        return 0.0
    return 100.0 * SequenceMatcher(None, normalized_text, normalized_target).ratio()


def crop_by_ratio(
    image: np.ndarray[Any, Any], roi: RatioROI
) -> tuple[np.ndarray[Any, Any], PixelBounds]:
    """Crop an image using the exact clamping behavior proven in the notebook."""

    height, width = image.shape[:2]
    left, top, right, bottom = roi
    if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
        raise ValueError(f"Invalid ratio ROI: {roi}")

    x1 = max(0, min(width - 1, int(width * left)))
    y1 = max(0, min(height - 1, int(height * top)))
    x2 = max(x1 + 1, min(width, int(width * right)))
    y2 = max(y1 + 1, min(height, int(height * bottom)))
    return image[y1:y2, x1:x2].copy(), (x1, y1, x2, y2)


def make_preprocessing_variants(
    crop: np.ndarray[Any, Any], *, upscale_factor: int = 4
) -> dict[str, np.ndarray[Any, Any]]:
    """Create the notebook's bounded grayscale, CLAHE, and Otsu variants."""

    if upscale_factor <= 0:
        raise ValueError("upscale_factor must be positive")
    if crop.size == 0:
        raise ValueError("Cannot preprocess an empty OCR crop")

    if crop.ndim == 2:
        gray = crop
    elif crop.ndim == 3 and crop.shape[2] == 3:
        gray = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
    elif crop.ndim == 3 and crop.shape[2] == 4:
        gray = cv2.cvtColor(crop, cv2.COLOR_BGRA2GRAY)
    else:
        raise ValueError(f"Unsupported OCR crop shape: {crop.shape}")

    upscaled = cv2.resize(
        gray,
        None,
        fx=upscale_factor,
        fy=upscale_factor,
        interpolation=cv2.INTER_CUBIC,
    )
    clahe = cv2.createCLAHE(clipLimit=2.0, tileGridSize=(8, 8)).apply(upscaled)
    _, otsu = cv2.threshold(
        clahe,
        0,
        255,
        cv2.THRESH_BINARY + cv2.THRESH_OTSU,
    )
    return {
        "grayscale_upscaled": upscaled,
        "clahe": clahe,
        "otsu": otsu,
    }


def _normalized_tokens(text: str) -> tuple[str, ...]:
    # Token boundaries are retained for the phrase-anchor gate.  This prevents
    # an unrelated occurrence of "assisted" from inheriting a nearby "ai"
    # buried inside another word.
    raw_tokens = re.findall(r"[A-Za-z0-9|!]+", unicodedata.normalize("NFKD", str(text)))
    return tuple(value for token in raw_tokens if (value := normalize_ocr_text(token)))


def _anchored_phrase_candidates(text: str) -> tuple[str, ...]:
    tokens = _normalized_tokens(text)
    candidates: list[str] = []

    def add_suffix_windows(prefix: str, start: int, *, max_pieces: int = 3) -> None:
        """Join only adjacent assisted-like fragments after a proven AI anchor."""

        if start >= len(tokens) or not tokens[start].startswith(("a", "s")):
            return
        for pieces in range(1, min(max_pieces, len(tokens) - start) + 1):
            candidates.append(prefix + "".join(tokens[start : start + pieces]))

    for index, token in enumerate(tokens):
        # Normalization turns Al, A1, A| and A! into the intended "ai".
        if token == "ai":
            add_suffix_windows("ai", index + 1)
        # Tesseract sometimes separates a dotted A.I. into two tokens.
        if token == "a" and index + 1 < len(tokens) and tokens[index + 1] == "i":
            add_suffix_windows("ai", index + 2)
        # It also commonly merges the two watermark words.  Requiring the
        # suffix to start like "assisted" rejects merged unrelated "aim...";
        # bounded following windows recover readings such as ``AIas sisted``.
        if token.startswith("ai") and len(token) > 3 and token[2] in {"a", "s"}:
            candidates.append(token)
            add_suffix_windows(token, index + 1)
    return tuple(dict.fromkeys(candidates))


def _phrase_score(text: str, target: str) -> tuple[bool, float]:
    target_normalized = normalize_ocr_text(target)
    candidates = _anchored_phrase_candidates(text)
    if not candidates:
        return False, similarity_score(text, target)
    return True, max(
        100.0 * SequenceMatcher(None, candidate, target_normalized).ratio()
        for candidate in candidates
    )


def _decode_image(image: ImageInput, *, image_index: int) -> np.ndarray[Any, Any]:
    if isinstance(image, np.ndarray):
        decoded = image
    else:
        try:
            if isinstance(image, (str, os.PathLike)):
                raw = np.fromfile(str(Path(image)), dtype=np.uint8)
            else:
                raw = np.frombuffer(bytes(image), dtype=np.uint8)
        except (OSError, TypeError, ValueError) as exc:
            raise OCRImageDecodeError(
                f"Could not read OCR image input: {exc}", image_index=image_index
            ) from exc
        if raw.size == 0:
            raise OCRImageDecodeError("OCR image input is empty", image_index=image_index)
        try:
            decoded = cv2.imdecode(raw, cv2.IMREAD_COLOR)
        except cv2.error as exc:
            raise OCRImageDecodeError(
                f"OpenCV could not decode OCR image bytes: {exc}",
                image_index=image_index,
            ) from exc

    if decoded is None or decoded.size == 0 or decoded.ndim not in (2, 3):
        raise OCRImageDecodeError(
            "OCR image did not decode into a supported pixel array",
            image_index=image_index,
        )
    if decoded.shape[0] < 2 or decoded.shape[1] < 2:
        raise OCRImageDecodeError(
            f"OCR image is too small: {decoded.shape[1]}x{decoded.shape[0]}",
            image_index=image_index,
        )
    return np.ascontiguousarray(decoded)


def resize_image_long_edge(
    image: ImageInput,
    size: int,
    *,
    image_index: int = 0,
) -> np.ndarray[Any, Any]:
    """Decode an image and downscale its longest edge with the operational interpolation."""

    if size < 2:
        raise ValueError("Long-edge size must be at least 2 pixels")
    decoded = _decode_image(image, image_index=image_index)
    height, width = decoded.shape[:2]
    longest = max(height, width)
    if longest <= size:
        return decoded
    scale = size / longest
    try:
        resized = cv2.resize(decoded, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)
    except cv2.error as exc:
        raise OCRProcessingError(
            f"Could not resize OCR validation image: {exc}", image_index=image_index
        ) from exc
    return np.ascontiguousarray(resized)


class OCRDetector:
    """Detect ``AI assisted`` using bounded lower-right OCR attempts."""

    def __init__(
        self,
        config: AppConfig | None = None,
        *,
        runner: OCRRunner | None = None,
        tesseract_path: str | os.PathLike[str] | None = None,
    ) -> None:
        self.config = config or AppConfig()
        self._runner: OCRRunner = runner or TesseractRunner(tesseract_path)
        self._confirmation_upscale_factor = max(
            self.config.ocr_upscale_factor + 2,
            math.ceil(self.config.ocr_upscale_factor * 1.5),
        )
        self._validate_settings()
        self.fingerprint = self._build_fingerprint()

    def _validate_settings(self) -> None:
        if not self.config.ocr_rois:
            raise ValueError("At least one OCR ROI is required")
        if not (
            0 <= self.config.ocr_borderline_threshold <= self.config.ocr_match_threshold <= 100
        ):
            raise ValueError("Invalid OCR similarity thresholds")

    def _build_fingerprint(self) -> str:
        raw_provenance = getattr(self._runner, "provenance", {})
        runner_provenance = (
            {str(key): str(value) for key, value in raw_provenance.items()}
            if isinstance(raw_provenance, Mapping)
            else {}
        )
        values = {
            "detector_version": DETECTOR_VERSION,
            "preprocessing_version": PREPROCESSING_VERSION,
            "target": normalize_ocr_text(TARGET_TEXT),
            "rois": self.config.ocr_rois,
            "upscale_factor": self.config.ocr_upscale_factor,
            "confirmation_upscale_factor": self._confirmation_upscale_factor,
            "preprocessing_variants": PREPROCESSING_VARIANTS,
            "match_threshold": self.config.ocr_match_threshold,
            "borderline_threshold": self.config.ocr_borderline_threshold,
            "timeout_seconds": self.config.ocr_timeout_seconds,
            "image_budget_seconds": self.config.ocr_image_budget_seconds,
            "tesseract_config": TESSERACT_CONFIG,
            "tesseract_version": self._runner.version,
            "runner_class": (f"{type(self._runner).__module__}.{type(self._runner).__qualname__}"),
            "runner_provenance": runner_provenance,
            "opencv_version": cv2.__version__,
            "numpy_version": np.__version__,
            "pytesseract_version": pytesseract.__version__,
            "python_version": platform.python_version(),
            "unicode_data_version": unicodedata.unidata_version,
        }
        encoded = json.dumps(values, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _attempt(
        self,
        processed: np.ndarray[Any, Any],
        *,
        roi: RatioROI,
        roi_index: int,
        pixel_bounds: PixelBounds,
        variant_name: str,
        image_index: int,
        source_width: int,
        source_height: int,
        confirmation_attempt: bool,
        detector_deadline: float,
    ) -> OCREvidence:
        started = time.monotonic()
        remaining = detector_deadline - started
        if remaining <= 0:
            raise OCRTimeoutError(
                f"OCR image exceeded the {self.config.ocr_image_budget_seconds:.3g}s aggregate budget",
                image_index=image_index,
            )
        attempt_timeout = min(self.config.ocr_timeout_seconds, remaining)
        try:
            invocation = self._runner.recognize(
                processed,
                timeout_seconds=attempt_timeout,
            )
        except OCRTimeoutError as exc:
            # Attach the gallery index even when the low-level adapter does not
            # know it, preserving actionable failure evidence for retry queues.
            raise OCRTimeoutError(str(exc), image_index=image_index) from exc
        except OCRDetectorError:
            raise
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            if "timeout" in str(exc).casefold():
                raise OCRTimeoutError(
                    f"Tesseract exceeded the {attempt_timeout:.3g}s bounded timeout",
                    image_index=image_index,
                ) from exc
            raise OCRProcessingError(f"OCR runner failed: {exc}", image_index=image_index) from exc
        elapsed = time.monotonic() - started
        normalized = normalize_ocr_text(invocation.text)
        anchored, score = _phrase_score(invocation.text, TARGET_TEXT)
        return OCREvidence(
            raw_text=invocation.text,
            normalized_text=normalized,
            similarity_score=round(score, 2),
            tesseract_confidence=invocation.confidence,
            roi=roi,
            roi_index=roi_index,
            pixel_bounds=pixel_bounds,
            preprocessing_variant=variant_name,
            image_index=image_index,
            elapsed_seconds=elapsed,
            phrase_anchor_present=anchored,
            confirmation_attempt=confirmation_attempt,
            source_width=source_width,
            source_height=source_height,
        )

    def detect_image(
        self,
        image: ImageInput,
        *,
        image_index: int = 0,
        high_resolution_image: ImageInput | None = None,
    ) -> OCRDetectionResult:
        """Inspect one image and stop immediately on confirmed evidence.

        A borderline base attempt is never accepted by itself.  It is rerun
        against ``high_resolution_image`` when supplied, otherwise against a
        higher-scale crop with all alternate preprocessing variants.  The
        confirmation must meet the high match threshold.
        """

        detector_started = time.monotonic()
        detector_deadline = detector_started + self.config.ocr_image_budget_seconds
        decoded = _decode_image(image, image_index=image_index)
        source_height, source_width = decoded.shape[:2]
        attempts: list[OCREvidence] = []
        best: OCREvidence | None = None
        borderlines: list[OCREvidence] = []

        try:
            for roi_index, configured_roi in enumerate(self.config.ocr_rois):
                roi: RatioROI = configured_roi
                crop, bounds = crop_by_ratio(decoded, roi)
                variants = make_preprocessing_variants(
                    crop, upscale_factor=self.config.ocr_upscale_factor
                )
                for variant_name, processed in variants.items():
                    evidence = self._attempt(
                        processed,
                        roi=roi,
                        roi_index=roi_index,
                        pixel_bounds=bounds,
                        variant_name=variant_name,
                        image_index=image_index,
                        source_width=source_width,
                        source_height=source_height,
                        confirmation_attempt=False,
                        detector_deadline=detector_deadline,
                    )
                    attempts.append(evidence)
                    if best is None or evidence.similarity_score > best.similarity_score:
                        best = evidence

                    if not evidence.phrase_anchor_present:
                        continue
                    if evidence.similarity_score >= 100.0:
                        return self._positive_result(
                            evidence,
                            attempts,
                            detector_started,
                            "clear_normalized_phrase",
                        )
                    if evidence.similarity_score >= self.config.ocr_match_threshold:
                        return self._positive_result(
                            evidence,
                            attempts,
                            detector_started,
                            "high_similarity_phrase",
                        )
                    if evidence.similarity_score >= self.config.ocr_borderline_threshold:
                        borderlines.append(evidence)

            # A complete moderate-resolution miss is not reliable evidence of
            # absence.  When the caller has fetched a larger asset, inspect the
            # *entire* configured ROI/variant matrix on those bytes.  Restricting
            # the larger asset to an ROI selected by moderate OCR would recreate
            # the false-negative we are trying to avoid: tiny text can produce no
            # moderate anchor at all.
            if high_resolution_image is not None:
                high_source = _decode_image(high_resolution_image, image_index=image_index)
                high_height, high_width = high_source.shape[:2]
                high_borderline = False
                for roi_index, configured_roi in enumerate(self.config.ocr_rois):
                    roi = configured_roi
                    high_crop, high_bounds = crop_by_ratio(high_source, roi)
                    high_variants = make_preprocessing_variants(
                        high_crop,
                        upscale_factor=self._confirmation_upscale_factor,
                    )
                    for variant_name, processed in high_variants.items():
                        confirmation = self._attempt(
                            processed,
                            roi=roi,
                            roi_index=roi_index,
                            pixel_bounds=high_bounds,
                            variant_name=f"high_resolution_{variant_name}",
                            image_index=image_index,
                            source_width=high_width,
                            source_height=high_height,
                            confirmation_attempt=True,
                            detector_deadline=detector_deadline,
                        )
                        attempts.append(confirmation)
                        if best is None or confirmation.similarity_score > best.similarity_score:
                            best = confirmation
                        if not confirmation.phrase_anchor_present:
                            continue
                        if confirmation.similarity_score >= self.config.ocr_match_threshold:
                            reason = (
                                "borderline_confirmed_at_higher_resolution"
                                if borderlines
                                else "high_resolution_phrase_after_moderate_miss"
                            )
                            return self._positive_result(
                                confirmation,
                                attempts,
                                detector_started,
                                reason,
                                borderline_rechecked=True,
                            )
                        high_borderline = high_borderline or (
                            confirmation.similarity_score >= self.config.ocr_borderline_threshold
                        )

                return OCRDetectionResult(
                    detected=False,
                    confidence=best.similarity_score if best is not None else 0.0,
                    decision_reason=(
                        "high_resolution_borderline_not_confirmed"
                        if high_borderline
                        else "high_resolution_completed_without_phrase"
                    ),
                    best_evidence=best,
                    attempts=tuple(attempts),
                    fingerprint=self.fingerprint,
                    elapsed_seconds=time.monotonic() - detector_started,
                    borderline_rechecked=True,
                )

            if borderlines:
                # Confirm only the strongest candidate's ROI.  This keeps the
                # retry bounded while requiring genuinely independent evidence.
                candidate = max(borderlines, key=lambda item: item.similarity_score)
                confirm_source = decoded
                confirm_height, confirm_width = confirm_source.shape[:2]
                confirm_crop, confirm_bounds = crop_by_ratio(confirm_source, candidate.roi)
                confirm_variants = make_preprocessing_variants(
                    confirm_crop,
                    upscale_factor=self._confirmation_upscale_factor,
                )
                for variant_name, processed in confirm_variants.items():
                    confirmation = self._attempt(
                        processed,
                        roi=candidate.roi,
                        roi_index=candidate.roi_index,
                        pixel_bounds=confirm_bounds,
                        variant_name=f"high_resolution_{variant_name}",
                        image_index=image_index,
                        source_width=confirm_width,
                        source_height=confirm_height,
                        confirmation_attempt=True,
                        detector_deadline=detector_deadline,
                    )
                    attempts.append(confirmation)
                    if best is None or confirmation.similarity_score > best.similarity_score:
                        best = confirmation
                    if (
                        confirmation.phrase_anchor_present
                        and confirmation.similarity_score >= self.config.ocr_match_threshold
                    ):
                        return self._positive_result(
                            confirmation,
                            attempts,
                            detector_started,
                            "borderline_confirmed_at_higher_resolution",
                            borderline_rechecked=True,
                        )

                return OCRDetectionResult(
                    detected=False,
                    confidence=best.similarity_score if best is not None else 0.0,
                    decision_reason="borderline_not_independently_confirmed",
                    best_evidence=best,
                    attempts=tuple(attempts),
                    fingerprint=self.fingerprint,
                    elapsed_seconds=time.monotonic() - detector_started,
                    borderline_rechecked=True,
                )

            return OCRDetectionResult(
                detected=False,
                confidence=best.similarity_score if best is not None else 0.0,
                decision_reason="all_lower_right_attempts_completed_without_phrase",
                best_evidence=best,
                attempts=tuple(attempts),
                fingerprint=self.fingerprint,
                elapsed_seconds=time.monotonic() - detector_started,
            )
        except cv2.error as exc:
            raise OCRProcessingError(
                f"OpenCV OCR preprocessing failed: {exc}", image_index=image_index
            ) from exc
        except ValueError as exc:
            raise OCRProcessingError(
                f"OCR preprocessing failed: {exc}", image_index=image_index
            ) from exc

    def _positive_result(
        self,
        evidence: OCREvidence,
        attempts: list[OCREvidence],
        started: float,
        reason: str,
        *,
        borderline_rechecked: bool = False,
    ) -> OCRDetectionResult:
        return OCRDetectionResult(
            detected=True,
            confidence=evidence.similarity_score,
            decision_reason=reason,
            best_evidence=evidence,
            attempts=tuple(attempts),
            fingerprint=self.fingerprint,
            elapsed_seconds=time.monotonic() - started,
            borderline_rechecked=borderline_rechecked,
        )

    # Short aliases keep call sites readable and retain notebook-like usage.
    def detect(
        self,
        image: ImageInput,
        *,
        image_index: int = 0,
        high_resolution_image: ImageInput | None = None,
    ) -> OCRDetectionResult:
        return self.detect_image(
            image,
            image_index=image_index,
            high_resolution_image=high_resolution_image,
        )

    def __call__(
        self,
        image: ImageInput,
        *,
        image_index: int = 0,
        high_resolution_image: ImageInput | None = None,
    ) -> OCRDetectionResult:
        return self.detect_image(
            image,
            image_index=image_index,
            high_resolution_image=high_resolution_image,
        )


def detect_ai_assisted(
    image: ImageInput,
    *,
    config: AppConfig | None = None,
    detector: OCRDetector | None = None,
    image_index: int = 0,
    high_resolution_image: ImageInput | None = None,
) -> OCRDetectionResult:
    """Functional convenience wrapper for notebook and CLI callers."""

    active_detector = detector or OCRDetector(config)
    return active_detector.detect_image(
        image,
        image_index=image_index,
        high_resolution_image=high_resolution_image,
    )


__all__ = [
    "DETECTOR_VERSION",
    "PREPROCESSING_VARIANTS",
    "TARGET_TEXT",
    "OCRDetectionResult",
    "OCRDetector",
    "OCRDetectorError",
    "OCREvidence",
    "OCRImageDecodeError",
    "OCRInvocation",
    "OCRProcessingError",
    "OCRRunner",
    "OCRTimeoutError",
    "TesseractNotFoundError",
    "TesseractRunner",
    "crop_by_ratio",
    "detect_ai_assisted",
    "discover_tesseract",
    "make_preprocessing_variants",
    "normalize_ocr_text",
    "resize_image_long_edge",
    "similarity_score",
]
