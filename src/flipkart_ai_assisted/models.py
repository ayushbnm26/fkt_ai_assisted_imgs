"""Typed contracts shared by the pipeline's independently testable stages.

The status model deliberately distinguishes definitive answers from every kind
of incomplete work.  Only :class:`JobStatus.YES` and :class:`JobStatus.NO` may
be projected into the official two-column workbook.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from pathlib import Path
from typing import Any


class JobStatus(StrEnum):
    """Durable technical states projected onto the three-value business contract."""

    PENDING = "PENDING"
    IN_PROGRESS = "IN_PROGRESS"
    YES = "YES"
    NO = "NO"
    RETRYABLE_ERROR = "RETRYABLE_ERROR"
    TERMINAL_ERROR = "TERMINAL_ERROR"
    BLOCKED = "BLOCKED"
    PARTIAL = "PARTIAL"

    @property
    def definitive(self) -> bool:
        return self in {JobStatus.YES, JobStatus.NO}

    @property
    def excel_value(self) -> str:
        if self is JobStatus.YES:
            return "Yes"
        if self is JobStatus.NO:
            return "No"
        return "Can't Confirm"


class ErrorCode(StrEnum):
    """Stable machine-readable failure classification used in state and logs."""

    INVALID_FSN = "INVALID_FSN"
    EMPTY_FSN = "EMPTY_FSN"
    PAGE_NOT_FOUND = "PAGE_NOT_FOUND"
    PAGE_TIMEOUT = "PAGE_TIMEOUT"
    HTTP_403 = "HTTP_403"
    HTTP_429 = "HTTP_429"
    HTTP_5XX = "HTTP_5XX"
    ANTI_BOT_PAGE = "ANTI_BOT_PAGE"
    CAPTCHA_DETECTED = "CAPTCHA_DETECTED"
    PRODUCT_IDENTITY_MISSING = "PRODUCT_IDENTITY_MISSING"
    PRODUCT_ID_MISMATCH = "PRODUCT_ID_MISMATCH"
    REDIRECT_OUT_OF_SCOPE = "REDIRECT_OUT_OF_SCOPE"
    GALLERY_NOT_FOUND = "GALLERY_NOT_FOUND"
    GALLERY_AMBIGUOUS = "GALLERY_AMBIGUOUS"
    NO_PRODUCT_IMAGES = "NO_PRODUCT_IMAGES"
    PARTIAL_GALLERY = "PARTIAL_GALLERY"
    IMAGE_LIMIT_EXCEEDED = "IMAGE_LIMIT_EXCEEDED"
    INVALID_IMAGE_URL = "INVALID_IMAGE_URL"
    IMAGE_DOWNLOAD_TIMEOUT = "IMAGE_DOWNLOAD_TIMEOUT"
    IMAGE_HTTP_ERROR = "IMAGE_HTTP_ERROR"
    IMAGE_TOO_LARGE = "IMAGE_TOO_LARGE"
    INVALID_IMAGE_CONTENT = "INVALID_IMAGE_CONTENT"
    IMAGE_DECODE_FAILED = "IMAGE_DECODE_FAILED"
    OCR_TIMEOUT = "OCR_TIMEOUT"
    OCR_FAILED = "OCR_FAILED"
    FSN_DEADLINE_EXCEEDED = "FSN_DEADLINE_EXCEEDED"
    BROWSER_CRASH = "BROWSER_CRASH"
    CHECKPOINT_WRITE_FAILED = "CHECKPOINT_WRITE_FAILED"
    EXCEL_EXPORT_FAILED = "EXCEL_EXPORT_FAILED"
    OUTPUT_VALIDATION_FAILED = "OUTPUT_VALIDATION_FAILED"
    EVIDENCE_RETENTION_FAILED = "EVIDENCE_RETENTION_FAILED"
    UNEXPECTED_ERROR = "UNEXPECTED_ERROR"


class Stage(StrEnum):
    INPUT = "input"
    PAGE_FETCH = "page_fetch"
    BROWSER = "browser"
    IDENTITY = "identity"
    GALLERY = "gallery"
    IMAGE_DOWNLOAD = "image_download"
    IMAGE_DECODE = "image_decode"
    OCR = "ocr"
    PERSISTENCE = "persistence"
    EXPORT = "export"
    PIPELINE = "pipeline"


class ExtractionStrategy(StrEnum):
    EMBEDDED_STATE = "embedded_state"
    STRUCTURED_DATA = "structured_data"
    NETWORK_RESPONSE = "network_response"
    DOM_PRIMARY_GALLERY = "dom_primary_gallery"


class MediaType(StrEnum):
    IMAGE = "image"
    VIDEO = "video"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class InputRow:
    """One source row; original text/order remains untouched for projection."""

    row_number: int
    original_fsn: str
    normalized_fsn: str | None
    validation_error: ErrorCode | None = None


@dataclass(frozen=True, slots=True)
class InputDataset:
    path: Path
    workbook_sha256: str
    sheet_name: str
    headers: tuple[str, ...]
    rows: tuple[InputRow, ...]
    unique_fsns: tuple[str, ...]
    duplicate_count: int
    empty_count: int
    invalid_count: int


@dataclass(frozen=True, slots=True)
class IdentityEvidence:
    source: str
    observed_fsn: str
    authoritative: bool = True


@dataclass(frozen=True, slots=True)
class PageSnapshot:
    requested_fsn: str
    request_url: str
    final_url: str
    status_code: int
    html: str
    elapsed_seconds: float
    response_headers: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class VerifiedProductPage:
    snapshot: PageSnapshot
    active_fsn: str
    canonical_url: str | None
    evidence: tuple[IdentityEvidence, ...]


@dataclass(frozen=True, slots=True)
class GalleryMedia:
    requested_fsn: str
    verified_active_fsn: str
    extraction_strategy: ExtractionStrategy
    gallery_index: int
    source_path: str
    normalized_url: str
    media_type: MediaType
    acceptance_reason: str
    original_url: str | None = None
    rejection_reason: str | None = None


@dataclass(frozen=True, slots=True)
class GalleryExtraction:
    requested_fsn: str
    active_fsn: str
    strategy: ExtractionStrategy
    accepted: tuple[GalleryMedia, ...]
    complete: bool
    rejected: tuple[GalleryMedia, ...] = ()
    ownership_evidence: str = ""


@dataclass(frozen=True, slots=True)
class DownloadedImage:
    media: GalleryMedia
    content: bytes
    content_type: str
    sha256: str
    width: int
    height: int
    elapsed_seconds: float
    decode_elapsed_seconds: float = 0.0


@dataclass(frozen=True, slots=True)
class FailureRecord:
    fsn: str
    input_row_number: int | None
    run_id: str
    attempt_number: int
    stage: Stage
    error_code: ErrorCode
    message: str
    retryable: bool
    timestamp_utc: str
    elapsed_seconds: float
    http_status: int | None = None
    page_url: str | None = None
    image_index: int | None = None


@dataclass(slots=True)
class FSNMetrics:
    """Per-FSN counters and stage timings persisted as JSON for auditability."""

    images_discovered: int = 0
    images_accepted: int = 0
    images_rejected: int = 0
    images_downloaded: int = 0
    images_ocr_processed: int = 0
    ocr_invocations: int = 0
    cache_hits: int = 0
    high_resolution_fetches: int = 0
    early_stop: bool = False
    browser_fallback: bool = False
    extraction_strategy: str | None = None
    identity_verified: bool = False
    active_fsn: str | None = None
    identity_sources: list[str] = field(default_factory=list)
    gallery_complete: bool = False
    gallery_ownership: str | None = None
    stage_seconds: dict[str, float] = field(default_factory=dict)
    rejection_counts: dict[str, int] = field(default_factory=dict)
    attempt_history: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "images_discovered": self.images_discovered,
            "images_accepted": self.images_accepted,
            "images_rejected": self.images_rejected,
            "images_downloaded": self.images_downloaded,
            "images_ocr_processed": self.images_ocr_processed,
            "ocr_invocations": self.ocr_invocations,
            "cache_hits": self.cache_hits,
            "high_resolution_fetches": self.high_resolution_fetches,
            "early_stop": self.early_stop,
            "browser_fallback": self.browser_fallback,
            "extraction_strategy": self.extraction_strategy,
            "identity_verified": self.identity_verified,
            "active_fsn": self.active_fsn,
            "identity_sources": list(self.identity_sources),
            "gallery_complete": self.gallery_complete,
            "gallery_ownership": self.gallery_ownership,
            "stage_seconds": dict(self.stage_seconds),
            "rejection_counts": dict(self.rejection_counts),
            "attempt_history": [dict(item) for item in self.attempt_history],
            "metrics_scope": "latest_attempt_with_prior_attempt_history",
        }


@dataclass(frozen=True, slots=True)
class FSNResult:
    fsn: str
    status: JobStatus
    attempt_number: int
    elapsed_seconds: float
    metrics: FSNMetrics
    ocr_evidence: dict[str, Any] | None = None
    failure: FailureRecord | None = None

    def __post_init__(self) -> None:
        if self.status.definitive and self.failure is not None:
            raise ValueError("A definitive result cannot carry a failure")
        if not self.status.definitive and self.failure is None:
            raise ValueError("An unresolved result must explain its failure")


class PipelineError(RuntimeError):
    """Base exception carrying a stable code and retry classification."""

    def __init__(
        self,
        code: ErrorCode,
        message: str,
        *,
        stage: Stage,
        retryable: bool,
        http_status: int | None = None,
        url: str | None = None,
        image_index: int | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.stage = stage
        self.retryable = retryable
        self.http_status = http_status
        self.url = url
        self.image_index = image_index
        self.retry_after_seconds = retry_after_seconds


def parse_retry_after(value: str | None, *, now: datetime | None = None) -> float | None:
    """Parse an HTTP Retry-After delta or date; ignore malformed values."""

    if value is None:
        return None
    candidate = value.strip()
    if candidate.isascii() and candidate.isdigit():
        return float(int(candidate))
    try:
        retry_at = parsedate_to_datetime(candidate)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=UTC)
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)
    return max(0.0, (retry_at - current).total_seconds())
