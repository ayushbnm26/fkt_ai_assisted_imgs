"""Single validated configuration surface for all operational limits."""

from __future__ import annotations

import hashlib
import json
import tomllib
from dataclasses import asdict, dataclass, fields, replace
from datetime import timedelta, tzinfo
from datetime import timezone as fixed_timezone
from pathlib import Path
from typing import Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_ROIS: tuple[tuple[float, float, float, float], ...] = (
    (0.73, 0.935, 0.995, 0.995),
    (0.68, 0.920, 0.995, 0.995),
    (0.62, 0.890, 0.995, 0.995),
    (0.50, 0.840, 1.000, 1.000),
    (0.00, 0.800, 1.000, 1.000),
)
DEVELOPMENT_HARD_LIMIT = 60
_FALLBACK_TIMEZONES = {
    "Asia/Kolkata": fixed_timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata"),
    "Asia/Calcutta": fixed_timezone(timedelta(hours=5, minutes=30), name="Asia/Kolkata"),
}


def resolve_timezone(timezone_name: str) -> tzinfo:
    """Resolve a timezone name, falling back to fixed IST when zone data is absent."""

    try:
        return ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError:
        fallback = _FALLBACK_TIMEZONES.get(timezone_name)
        if fallback is not None:
            return fallback
        raise ValueError(f"Unknown IANA timezone: {timezone_name}") from None


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Typed configuration with conservative defaults for a first sample run."""

    input_path: Path = Path("flipkart test.xlsx")
    output_dir: Path = Path("output")
    state_db_path: Path = Path("state/checkpoint.db")
    log_dir: Path = Path("logs")
    artifact_dir: Path = Path("artifacts")
    positive_sample_path: Path = Path("img.webp")
    tesseract_path: Path | None = None

    sample_size: int = 12
    sample_seed: int = 20260713
    development_limit: int = 20
    page_concurrency: int = 4
    image_concurrency: int = 8
    browser_concurrency: int = 1
    ocr_workers: int = 2

    connect_timeout_seconds: float = 5.0
    read_timeout_seconds: float = 25.0
    image_timeout_seconds: float = 15.0
    decode_timeout_seconds: float = 5.0
    navigation_timeout_seconds: float = 25.0
    gallery_timeout_seconds: float = 15.0
    ocr_timeout_seconds: float = 8.0
    ocr_image_budget_seconds: float = 35.0
    fsn_deadline_seconds: float = 90.0
    cleanup_grace_seconds: float = 3.0
    retry_count: int = 2
    base_retry_delay_seconds: float = 0.75

    export_interval: int = 25
    max_page_bytes: int = 5 * 1024 * 1024
    max_browser_json_bytes: int = 10 * 1024 * 1024
    max_browser_json_responses: int = 32
    max_image_bytes: int = 20 * 1024 * 1024
    max_image_pixels: int = 40_000_000
    min_image_dimension: int = 100
    max_gallery_images: int = 40
    moderate_image_size: int = 832
    high_image_size: int = 1600

    ocr_rois: tuple[tuple[float, float, float, float], ...] = DEFAULT_ROIS
    ocr_upscale_factor: int = 4
    ocr_match_threshold: float = 90.0
    ocr_borderline_threshold: float = 78.0
    debug_retain_images: bool = False
    positive_evidence_retention_days: int = 90
    high_resolution_recheck: bool = True
    timezone: str = "Asia/Kolkata"

    log_level: str = "INFO"
    headless: bool = True
    user_agent: str = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0 Safari/537.36"
    )
    allowed_page_hosts: tuple[str, ...] = ("flipkart.com", "www.flipkart.com")
    # Flipkart's image CDN uses changing first-party hostnames. Host membership
    # validates destination safety only; gallery ownership is proven separately.
    allowed_media_host_suffixes: tuple[str, ...] = (
        "rukminim1.flixcart.com",
        "rukmini1.flixcart.com",
        "rukminim2.flixcart.com",
        ".flixcart.com",
    )
    full_run: bool = False
    confirm_full_run: bool = False

    def __post_init__(self) -> None:
        positive_ints = {
            "sample_size": self.sample_size,
            "development_limit": self.development_limit,
            "page_concurrency": self.page_concurrency,
            "image_concurrency": self.image_concurrency,
            "browser_concurrency": self.browser_concurrency,
            "ocr_workers": self.ocr_workers,
            "export_interval": self.export_interval,
            "max_page_bytes": self.max_page_bytes,
            "max_browser_json_bytes": self.max_browser_json_bytes,
            "max_browser_json_responses": self.max_browser_json_responses,
            "max_image_bytes": self.max_image_bytes,
            "max_image_pixels": self.max_image_pixels,
            "min_image_dimension": self.min_image_dimension,
            "max_gallery_images": self.max_gallery_images,
            "moderate_image_size": self.moderate_image_size,
            "high_image_size": self.high_image_size,
            "ocr_upscale_factor": self.ocr_upscale_factor,
            "positive_evidence_retention_days": self.positive_evidence_retention_days,
        }
        for name, int_value in positive_ints.items():
            if int_value <= 0:
                raise ValueError(f"{name} must be positive")
        timeouts: dict[str, float] = {
            "connect_timeout_seconds": self.connect_timeout_seconds,
            "read_timeout_seconds": self.read_timeout_seconds,
            "image_timeout_seconds": self.image_timeout_seconds,
            "decode_timeout_seconds": self.decode_timeout_seconds,
            "navigation_timeout_seconds": self.navigation_timeout_seconds,
            "gallery_timeout_seconds": self.gallery_timeout_seconds,
            "ocr_timeout_seconds": self.ocr_timeout_seconds,
            "ocr_image_budget_seconds": self.ocr_image_budget_seconds,
            "fsn_deadline_seconds": self.fsn_deadline_seconds,
            "cleanup_grace_seconds": self.cleanup_grace_seconds,
        }
        for name, timeout_value in timeouts.items():
            if timeout_value <= 0:
                raise ValueError(f"{name} must be positive")
        if self.retry_count < 0:
            raise ValueError("retry_count cannot be negative")
        if self.base_retry_delay_seconds < 0:
            raise ValueError("base_retry_delay_seconds cannot be negative")
        if self.development_limit > DEVELOPMENT_HARD_LIMIT:
            raise ValueError(
                f"development_limit cannot exceed the immutable safety ceiling "
                f"{DEVELOPMENT_HARD_LIMIT}"
            )
        if self.browser_concurrency != 1:
            raise ValueError("browser_concurrency must remain 1 for isolated crash recovery")
        if not 0 <= self.ocr_borderline_threshold <= self.ocr_match_threshold <= 100:
            raise ValueError("OCR thresholds must satisfy 0 <= borderline <= match <= 100")
        if not self.ocr_rois:
            raise ValueError("At least one OCR ROI is required")
        for roi in self.ocr_rois:
            left, top, right, bottom = roi
            if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
                raise ValueError(f"Invalid ratio ROI: {roi}")
        if self.full_run != self.confirm_full_run:
            raise ValueError("A full run requires both full_run and confirm_full_run")
        if self.input_path.expanduser().resolve() == self.state_db_path.expanduser().resolve():
            raise ValueError("state_db_path cannot be the immutable input workbook")
        try:
            resolve_timezone(self.timezone)
        except ValueError as exc:
            raise ValueError(f"Unknown IANA timezone: {self.timezone}") from exc

    def with_overrides(self, **values: Any) -> AppConfig:
        return replace(self, **values)

    def ensure_directories(self) -> None:
        for directory in (
            self.output_dir,
            self.state_db_path.parent,
            self.log_dir,
            self.artifact_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

    def semantic_fingerprint(self) -> str:
        """Hash knobs that can change extraction/OCR meaning during resume."""

        semantic_fields = (
            "max_image_bytes",
            "max_image_pixels",
            "min_image_dimension",
            "max_gallery_images",
            "moderate_image_size",
            "high_image_size",
            "ocr_rois",
            "ocr_upscale_factor",
            "ocr_match_threshold",
            "ocr_borderline_threshold",
            "high_resolution_recheck",
            "allowed_page_hosts",
            "allowed_media_host_suffixes",
        )
        values = asdict(self)
        data = {name: values[name] for name in semantic_fields}
        encoded = json.dumps(data, sort_keys=True, separators=(",", ":"), default=str).encode()
        return hashlib.sha256(encoded).hexdigest()

    def as_public_dict(self) -> dict[str, Any]:
        """Return log-safe configuration; no cookies or browser secrets exist here."""

        return cast(dict[str, Any], json.loads(json.dumps(asdict(self), default=str)))


_PATH_FIELDS = {
    "input_path",
    "output_dir",
    "state_db_path",
    "log_dir",
    "artifact_dir",
    "positive_sample_path",
    "tesseract_path",
}
_TUPLE_FIELDS = {"allowed_page_hosts", "allowed_media_host_suffixes"}


def load_config_file(path: str | Path | None) -> AppConfig:
    """Load an optional TOML file and reject unknown or malformed settings."""

    if path is None:
        return AppConfig()
    source = Path(path).expanduser().resolve()
    try:
        raw = tomllib.loads(source.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ValueError(f"Unable to read configuration {source}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("Configuration root must be a TOML table")
    allowed = {item.name for item in fields(AppConfig)}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ValueError(f"Unknown configuration keys: {', '.join(unknown)}")
    values: dict[str, Any] = dict(raw)
    for key in _PATH_FIELDS & values.keys():
        values[key] = Path(values[key])
    for key in _TUPLE_FIELDS & values.keys():
        if not isinstance(values[key], list):
            raise ValueError(f"{key} must be a TOML array")
        values[key] = tuple(str(item) for item in values[key])
    if "ocr_rois" in values:
        rois = values["ocr_rois"]
        if not isinstance(rois, list):
            raise ValueError("ocr_rois must be a TOML array of four-number arrays")
        values["ocr_rois"] = tuple(tuple(float(number) for number in roi) for roi in rois)
    try:
        return AppConfig(**values)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Invalid configuration {source}: {exc}") from exc
