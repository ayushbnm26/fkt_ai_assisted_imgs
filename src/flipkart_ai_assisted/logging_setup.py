"""Console and JSON-lines logging without leaking response bodies or secrets."""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_STANDARD_RECORD_KEYS = set(logging.makeLogRecord({}).__dict__) | {"message", "asctime"}


class JsonLineFormatter(logging.Formatter):
    """Serialize stable log fields while keeping arbitrary structured extras."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key.startswith("_") or key in _STANDARD_RECORD_KEYS:
                continue
            if key in {"args", "exc_info", "exc_text", "stack_info"}:
                continue
            try:
                json.dumps(value)
                payload[key] = value
            except (TypeError, ValueError):
                payload[key] = str(value)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _format_duration(seconds: object) -> str:
    if not isinstance(seconds, (int, float, str)):
        return "n/a"
    try:
        value = max(0.0, float(seconds))
    except (TypeError, ValueError):
        return "n/a"
    if value < 60:
        return f"{value:.1f}s"
    minutes, remainder = divmod(round(value), 60)
    if minutes < 60:
        return f"{minutes}m {remainder:02d}s"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}h {minutes:02d}m"


def _format_int(value: object, default: int = 0) -> str:
    if not isinstance(value, (int, float, str)):
        return str(default)
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return str(default)


class ConsoleFormatter(logging.Formatter):
    """Render operator progress as clean one-line status updates."""

    def format(self, record: logging.LogRecord) -> str:
        if getattr(record, "event", None) != "progress":
            prefix = f"{record.levelname}: " if record.levelno >= logging.WARNING else ""
            return f"{prefix}{record.getMessage()}"

        completed = _format_int(getattr(record, "completed", None))
        requested = _format_int(getattr(record, "requested", None))
        fsn = str(getattr(record, "current_fsn", "") or "")
        result = str(getattr(record, "result", "") or getattr(record, "status", "UNKNOWN"))
        attempts = _format_int(getattr(record, "attempts", None), default=1)
        elapsed = _format_duration(getattr(record, "fsn_elapsed_seconds", None))
        eta = _format_duration(getattr(record, "eta_seconds", None))
        images = _format_int(getattr(record, "images_accepted", None))
        ocr = _format_int(getattr(record, "ocr_invocations", None))
        cache = _format_int(getattr(record, "cache_hits", None))
        yes = _format_int(getattr(record, "yes", None))
        no = _format_int(getattr(record, "no", None))
        unresolved = _format_int(getattr(record, "unresolved", None))
        error_code = getattr(record, "error_code", None)
        suffix = f" | {error_code}" if error_code else ""
        return (
            f"[{completed}/{requested}] FSN {fsn} | {result} | {elapsed} | "
            f"attempts {attempts} | images {images} | OCR {ocr} | cache {cache} | "
            f"totals Yes {yes}, No {no}, Can't Confirm {unresolved} | ETA {eta}{suffix}"
        )


def configure_logging(log_dir: Path, level: str = "INFO") -> logging.Logger:
    """Configure application handlers once and return the package logger."""

    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("flipkart_ai_assisted")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    if logger.handlers:
        return logger

    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(ConsoleFormatter())
    console.setLevel(logger.level)

    json_handler = logging.FileHandler(log_dir / "run.jsonl", encoding="utf-8")
    json_handler.setFormatter(JsonLineFormatter())
    json_handler.setLevel(logging.DEBUG)

    text_handler = logging.FileHandler(log_dir / "application.log", encoding="utf-8")
    text_handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    text_handler.setLevel(logging.DEBUG)

    logger.addHandler(console)
    logger.addHandler(json_handler)
    logger.addHandler(text_handler)
    return logger


def close_logging() -> None:
    """Flush and close application handlers during graceful shutdown."""

    logger = logging.getLogger("flipkart_ai_assisted")
    for handler in list(logger.handlers):
        handler.flush()
        handler.close()
        logger.removeHandler(handler)
