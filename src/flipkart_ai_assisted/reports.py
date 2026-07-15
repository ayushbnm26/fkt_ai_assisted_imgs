"""Deterministic JSON/CSV/Markdown run artifacts and timing statistics."""

from __future__ import annotations

import csv
import json
import math
import statistics
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .config import AppConfig


@dataclass(frozen=True, slots=True)
class SelectionRecord:
    fsn: str
    input_row_number: int | None
    source: str = "workbook"


@dataclass(frozen=True, slots=True)
class FSNRunReport:
    fsn: str
    status: str
    definitive: bool
    attempts: int
    elapsed_seconds: float
    metrics: dict[str, Any] = field(default_factory=dict)
    error_code: str | None = None
    error_message: str | None = None
    skipped_existing: bool = False


@dataclass(frozen=True, slots=True)
class RunReport:
    run_id: str
    command: str
    started_at_utc: str
    ended_at_utc: str
    elapsed_seconds: float
    sample_seed: int | None
    selection: tuple[SelectionRecord, ...]
    fsns: tuple[FSNRunReport, ...]
    recovered_stale_fsns: tuple[str, ...] = ()

    @property
    def status_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.fsns:
            counts[item.status] = counts.get(item.status, 0) + 1
        return dict(sorted(counts.items()))

    @property
    def timing_statistics(self) -> dict[str, float | None]:
        values = sorted(item.elapsed_seconds for item in self.fsns if item.elapsed_seconds >= 0)
        if not values:
            return {
                key: None
                for key in ("minimum", "average", "median", "p50", "p90", "p95", "maximum")
            }

        def percentile(fraction: float) -> float:
            return values[max(0, math.ceil(fraction * len(values)) - 1)]

        return {
            "minimum": min(values),
            "average": statistics.fmean(values),
            "median": statistics.median(values),
            "p50": percentile(0.50),
            "p90": percentile(0.90),
            "p95": percentile(0.95),
            "maximum": max(values),
        }

    @property
    def operational_statistics(self) -> dict[str, Any]:
        count = len(self.fsns)
        definitive = sum(item.definitive for item in self.fsns)
        accepted = sum(int(item.metrics.get("images_accepted", 0)) for item in self.fsns)
        detector_calls = sum(int(item.metrics.get("images_ocr_processed", 0)) for item in self.fsns)
        ocr = sum(
            int(item.metrics.get("ocr_invocations", item.metrics.get("images_ocr_processed", 0)))
            for item in self.fsns
        )
        cache = sum(int(item.metrics.get("cache_hits", 0)) for item in self.fsns)
        high_resolution = sum(
            int(item.metrics.get("high_resolution_fetches", 0)) for item in self.fsns
        )
        browser = sum(bool(item.metrics.get("browser_fallback", False)) for item in self.fsns)
        stage_totals: dict[str, float] = {}
        for item in self.fsns:
            for stage, elapsed in item.metrics.get("stage_seconds", {}).items():
                stage_totals[str(stage)] = stage_totals.get(str(stage), 0.0) + float(elapsed)
        return {
            "fsn_count": count,
            "definitive_count": definitive,
            "definitive_percentage": 0.0 if not count else round(100 * definitive / count, 3),
            "images_accepted": accepted,
            "images_per_fsn": 0.0 if not count else accepted / count,
            "ocr_invocations": ocr,
            "detector_calls": detector_calls,
            "ocr_invocations_per_image": 0.0 if not accepted else ocr / accepted,
            "browser_fallback_count": browser,
            "browser_fallback_percentage": 0.0 if not count else round(100 * browser / count, 3),
            "cache_hits": cache,
            "cache_hit_percentage": (
                0.0
                if not (cache + detector_calls)
                else round(100 * cache / (cache + detector_calls), 3)
            ),
            "high_resolution_fetches": high_resolution,
            "high_resolution_fetch_percentage": (
                0.0 if not accepted else round(100 * high_resolution / accepted, 3)
            ),
            "projected_1800_fsn_wall_seconds": (
                None if not count else self.elapsed_seconds * 1800 / count
            ),
            "stage_totals_seconds": dict(sorted(stage_totals.items())),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "command": self.command,
            "started_at_utc": self.started_at_utc,
            "ended_at_utc": self.ended_at_utc,
            "elapsed_seconds": self.elapsed_seconds,
            "sample_seed": self.sample_seed,
            "selection": [asdict(item) for item in self.selection],
            "status_counts": self.status_counts,
            "timing_statistics_seconds": self.timing_statistics,
            "operational_statistics": self.operational_statistics,
            "recovered_stale_fsns": list(self.recovered_stale_fsns),
            "fsns": [asdict(item) for item in self.fsns],
        }


def utc_now_text() -> str:
    return datetime.now(UTC).isoformat()


def write_run_artifacts(config: AppConfig, report: RunReport) -> dict[str, Path]:
    """Write immutable per-run reports plus replaceable latest-run aliases."""

    config.output_dir.mkdir(parents=True, exist_ok=True)
    config.artifact_dir.mkdir(parents=True, exist_ok=True)
    run_output_dir = config.output_dir / "runs" / report.run_id
    run_artifact_dir = config.artifact_dir / "runs" / report.run_id
    run_output_dir.mkdir(parents=True, exist_ok=False)
    run_artifact_dir.mkdir(parents=True, exist_ok=False)
    summary_path = run_output_dir / "run_summary.json"
    timings_path = run_output_dir / "timings.csv"
    markdown_path = run_artifact_dir / "sample_run_report.md"

    summary_content = json.dumps(report.to_dict(), indent=2, sort_keys=True) + "\n"
    markdown_content = _markdown(report)
    _replace_text(summary_path, summary_content)
    _write_timings(timings_path, report)
    _replace_text(markdown_path, markdown_content)
    _replace_text(config.output_dir / "run_summary.json", summary_content)
    _write_timings(config.output_dir / "timings.csv", report)
    _replace_text(config.artifact_dir / "sample_run_report.md", markdown_content)
    return {"summary": summary_path, "timings": timings_path, "report": markdown_path}


def _replace_text(path: Path, content: str) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(content, encoding="utf-8", newline="\n")
    temporary.replace(path)


def _write_timings(path: Path, report: RunReport) -> None:
    temporary = path.with_name(f".{path.name}.tmp")
    stage_names = sorted(
        {str(stage) for item in report.fsns for stage in item.metrics.get("stage_seconds", {})}
    )
    with temporary.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(
            [
                "FSN",
                "Status",
                "Definitive",
                "Attempts",
                "Elapsed Seconds",
                "Images Discovered",
                "Images Accepted",
                "Images Rejected",
                "Images Downloaded",
                "Images OCR Processed",
                "Tesseract Invocations",
                "High Resolution Fetches",
                "Cache Hits",
                "Early Stop",
                "Browser Fallback",
                *[f"Stage {name} Seconds" for name in stage_names],
            ]
        )
        for item in report.fsns:
            metrics = item.metrics
            stages = metrics.get("stage_seconds", {})
            writer.writerow(
                [
                    item.fsn,
                    item.status,
                    item.definitive,
                    item.attempts,
                    f"{item.elapsed_seconds:.6f}",
                    metrics.get("images_discovered", 0),
                    metrics.get("images_accepted", 0),
                    metrics.get("images_rejected", 0),
                    metrics.get("images_downloaded", 0),
                    metrics.get("images_ocr_processed", 0),
                    metrics.get("ocr_invocations", metrics.get("images_ocr_processed", 0)),
                    metrics.get("high_resolution_fetches", 0),
                    metrics.get("cache_hits", 0),
                    metrics.get("early_stop", False),
                    metrics.get("browser_fallback", False),
                    *[f"{float(stages.get(name, 0.0)):.6f}" for name in stage_names],
                ]
            )
    temporary.replace(path)


def _markdown(report: RunReport) -> str:
    timings = report.timing_statistics
    lines = [
        "# Bounded sample run report",
        "",
        f"- Run ID: `{report.run_id}`",
        f"- Command: `{report.command}`",
        f"- Started: {report.started_at_utc}",
        f"- Ended: {report.ended_at_utc}",
        f"- Wall time: {report.elapsed_seconds:.3f} seconds",
        f"- Sample seed: {report.sample_seed if report.sample_seed is not None else 'n/a'}",
        f"- Status counts: `{json.dumps(report.status_counts, sort_keys=True)}`",
        f"- Timing seconds: `{json.dumps(timings, sort_keys=True)}`",
        f"- Operational metrics: `{json.dumps(report.operational_statistics, sort_keys=True)}`",
        "",
        "## Selected FSNs",
        "",
        "| Input row | FSN | Source |",
        "|---:|---|---|",
    ]
    lines.extend(
        f"| {item.input_row_number or ''} | `{item.fsn}` | {item.source} |"
        for item in report.selection
    )
    lines.extend(
        [
            "",
            "## Outcomes",
            "",
            "| FSN | Status | Attempts | Seconds | Gallery | Accepted | OCR | Cache | Error |",
            "|---|---|---:|---:|---|---:|---:|---:|---|",
        ]
    )
    for item in report.fsns:
        metrics = item.metrics
        lines.append(
            "| {fsn} | {status} | {attempts} | {seconds:.3f} | {strategy} | "
            "{accepted} | {ocr} | {cache} | {error} |".format(
                fsn=item.fsn,
                status=item.status,
                attempts=item.attempts,
                seconds=item.elapsed_seconds,
                strategy=metrics.get("extraction_strategy") or "",
                accepted=metrics.get("images_accepted", 0),
                ocr=metrics.get("images_ocr_processed", 0),
                cache=metrics.get("cache_hits", 0),
                error=item.error_code or "",
            )
        )
    if report.recovered_stale_fsns:
        lines.extend(
            [
                "",
                "## Recovery",
                "",
                "Reclaimed stale jobs: "
                + ", ".join(f"`{fsn}`" for fsn in report.recovered_stale_fsns),
            ]
        )
    lines.append("")
    return "\n".join(lines)
