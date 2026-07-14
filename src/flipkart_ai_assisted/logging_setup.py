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


def configure_logging(log_dir: Path, level: str = "INFO") -> logging.Logger:
    """Configure application handlers once and return the package logger."""

    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("flipkart_ai_assisted")
    logger.setLevel(getattr(logging, level.upper(), logging.INFO))
    logger.propagate = False
    if logger.handlers:
        return logger

    console = logging.StreamHandler(sys.stderr)
    console.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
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
