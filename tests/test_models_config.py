from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest

from flipkart_ai_assisted.config import AppConfig
from flipkart_ai_assisted.models import (
    ErrorCode,
    FSNMetrics,
    FSNResult,
    JobStatus,
    parse_retry_after,
)


def test_retry_after_parses_delta_and_http_date_without_trusting_malformed_values() -> None:
    now = datetime(2026, 7, 13, 8, 0, tzinfo=UTC)
    assert parse_retry_after("17", now=now) == 17.0
    assert parse_retry_after("Mon, 13 Jul 2026 08:00:09 GMT", now=now) == 9.0
    assert parse_retry_after("not-a-delay", now=now) is None


def test_only_definitive_statuses_have_excel_values() -> None:
    assert JobStatus.YES.excel_value == "Yes"
    assert JobStatus.NO.excel_value == "No"
    assert all(
        status.excel_value is None
        for status in JobStatus
        if status not in {JobStatus.YES, JobStatus.NO}
    )


def test_definitive_result_cannot_carry_failure() -> None:
    result = FSNResult(
        fsn="MATEFGWNWFGUHRX2",
        status=JobStatus.NO,
        attempt_number=1,
        elapsed_seconds=1.0,
        metrics=FSNMetrics(),
    )
    assert result.status is JobStatus.NO


def test_unresolved_result_requires_failure() -> None:
    with pytest.raises(ValueError, match="explain"):
        FSNResult(
            fsn="MATEFGWNWFGUHRX2",
            status=JobStatus.PARTIAL,
            attempt_number=1,
            elapsed_seconds=1.0,
            metrics=FSNMetrics(),
        )


def test_config_rejects_unsafe_values() -> None:
    with pytest.raises(ValueError, match="image_concurrency"):
        AppConfig(image_concurrency=0)
    with pytest.raises(ValueError, match="threshold"):
        AppConfig(ocr_borderline_threshold=95, ocr_match_threshold=90)
    with pytest.raises(ValueError, match="full run"):
        AppConfig(full_run=True, confirm_full_run=False)
    with pytest.raises(ValueError, match="state_db_path"):
        AppConfig(input_path=Path("same.xlsx"), state_db_path=Path("same.xlsx"))
    with pytest.raises(ValueError, match="immutable safety ceiling"):
        AppConfig(development_limit=21)
    with pytest.raises(ValueError, match="base_retry_delay_seconds"):
        AppConfig(base_retry_delay_seconds=-0.1)


def test_config_semantic_fingerprint_ignores_output_location() -> None:
    first = AppConfig()
    second = first.with_overrides(output_dir=first.output_dir / "somewhere")
    assert first.semantic_fingerprint() == second.semantic_fingerprint()
    changed = first.with_overrides(ocr_match_threshold=92.0)
    assert first.semantic_fingerprint() != changed.semantic_fingerprint()
    assert ErrorCode.OCR_TIMEOUT.value == "OCR_TIMEOUT"
