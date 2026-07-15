from __future__ import annotations

import json
from pathlib import Path

from flipkart_ai_assisted.config import AppConfig
from flipkart_ai_assisted.reports import (
    FSNRunReport,
    RunReport,
    SelectionRecord,
    write_run_artifacts,
)


def _report(run_id: str) -> RunReport:
    return RunReport(
        run_id=run_id,
        command="sample",
        started_at_utc="2026-07-13T00:00:00+00:00",
        ended_at_utc="2026-07-13T00:00:01+00:00",
        elapsed_seconds=1.0,
        sample_seed=123,
        selection=(SelectionRecord("FSN0001", 2),),
        fsns=(
            FSNRunReport(
                fsn="FSN0001",
                status="NO",
                definitive=True,
                attempts=1,
                elapsed_seconds=1.0,
            ),
        ),
    )


def test_reports_keep_immutable_per_run_files_and_update_latest_aliases(tmp_path: Path) -> None:
    config = AppConfig(
        output_dir=tmp_path / "output",
        artifact_dir=tmp_path / "artifacts",
    )
    first = write_run_artifacts(config, _report("run-one"))
    second = write_run_artifacts(config, _report("run-two"))

    assert all(path.exists() for path in first.values())
    assert all(path.exists() for path in second.values())
    assert first["summary"] != second["summary"]
    assert json.loads(first["summary"].read_text(encoding="utf-8"))["run_id"] == "run-one"
    assert (
        json.loads((config.output_dir / "run_summary.json").read_text(encoding="utf-8"))["run_id"]
        == "run-two"
    )


def test_operational_statistics_distinguish_detector_calls_from_tesseract_invocations() -> None:
    report = RunReport(
        run_id="metrics",
        command="sample",
        started_at_utc="2026-07-13T00:00:00+00:00",
        ended_at_utc="2026-07-13T00:00:10+00:00",
        elapsed_seconds=10.0,
        sample_seed=1,
        selection=(SelectionRecord("FSN0001", 2),),
        fsns=(
            FSNRunReport(
                fsn="FSN0001",
                status="NO",
                definitive=True,
                attempts=1,
                elapsed_seconds=10.0,
                metrics={
                    "images_accepted": 2,
                    "images_ocr_processed": 3,
                    "ocr_invocations": 30,
                    "cache_hits": 1,
                    "high_resolution_fetches": 2,
                },
            ),
        ),
    )

    values = report.operational_statistics
    assert values["cache_hit_percentage"] == 25.0
    assert values["high_resolution_fetch_percentage"] == 100.0
    assert values["projected_1800_fsn_wall_seconds"] == 18_000.0
