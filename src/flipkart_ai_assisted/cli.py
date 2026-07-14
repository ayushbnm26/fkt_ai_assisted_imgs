"""Windows-compatible operator CLI for inspection, sampling, resume, and export."""

from __future__ import annotations

import argparse
import asyncio
import json
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__
from .config import AppConfig, load_config_file
from .exporter import ExportArtifacts, export_results
from .flipkart_client import FlipkartClient, normalize_fsn
from .gallery_extractor import FlipkartGalleryExtractor
from .image_fetcher import ImageFetcher
from .input_loader import assert_source_unchanged, load_input_workbook
from .logging_setup import close_logging, configure_logging
from .models import InputDataset, JobStatus
from .ocr_detector import OCRDetector
from .pipeline import Pipeline
from .reports import RunReport, SelectionRecord, write_run_artifacts
from .run_lock import ProcessLock
from .sampling import select_deterministic_sample
from .state_store import StateStore

EXTRACTION_ADAPTER_VERSION = "flipkart-embedded-multimedia-20260713-v1"
_SCOPE_METADATA_KEY = "active_run_scope"
_PROBE_METADATA_KEY = "probe_provenance"


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m flipkart_ai_assisted",
        description="Checkpointed Flipkart primary-gallery AI-assisted detector",
    )
    parser.add_argument("--config", type=Path, help="Optional TOML configuration file")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    inspect = commands.add_parser("inspect-input", help="Inspect and fingerprint an input workbook")
    _add_input(inspect)

    validate = commands.add_parser("validate-ocr", help="Run the supplied OCR sample validation")
    validate.add_argument("--positive", type=Path, help="Known positive image (default: config)")
    validate.add_argument(
        "--negative", type=Path, help="Optional independently sourced negative image"
    )
    validate.add_argument("--tesseract", type=Path, help="Explicit tesseract.exe path")

    probe = commands.add_parser("probe", help="Process exactly one explicit FSN")
    probe.add_argument("--fsn", required=True)
    _add_runtime(probe)

    sample = commands.add_parser("sample", help="Run a deterministic bounded workbook sample")
    _add_input(sample)
    _add_runtime(sample)
    sample.add_argument("--sample-size", type=int)
    sample.add_argument("--seed", type=int)

    run = commands.add_parser("run", help="Run/resume a bounded selection or confirmed full input")
    _add_input(run)
    _add_runtime(run)
    run.add_argument("--resume", action="store_true", help="Resume the durable active scope")
    run.add_argument("--limit", type=int, help="Process the first N unique FSNs (maximum 20)")
    run.add_argument("--full-run", action="store_true", default=None)
    run.add_argument("--confirm-full-run", action="store_true", default=None)

    retry = commands.add_parser("retry-failed", help="Retry retryable and partial jobs")
    _add_runtime(retry)
    retry.add_argument("--full-run", action="store_true", default=None)
    retry.add_argument("--confirm-full-run", action="store_true", default=None)

    export = commands.add_parser("export", help="Project current canonical SQLite state to Excel")
    export.add_argument("--state-db", type=Path)
    export.add_argument("--output-dir", type=Path)
    return parser


def _add_input(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--input", type=Path, help="Source XLSX workbook")
    parser.add_argument("--sheet", help="Worksheet name (default: first sheet)")


def _add_runtime(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state-db", type=Path)
    parser.add_argument("--output-dir", type=Path)
    parser.add_argument("--log-dir", type=Path)
    parser.add_argument("--artifact-dir", type=Path)
    parser.add_argument("--tesseract", type=Path)
    parser.add_argument("--page-concurrency", type=int)
    parser.add_argument("--image-concurrency", type=int)
    parser.add_argument("--ocr-workers", type=int)
    parser.add_argument("--fsn-deadline", type=float)
    parser.add_argument("--retry-count", type=int)
    parser.add_argument("--log-level")
    parser.add_argument("--headed", action="store_true", help="Show fallback browser window")


def _config(args: argparse.Namespace) -> AppConfig:
    base = load_config_file(args.config)
    mapping = {
        "input": "input_path",
        "state_db": "state_db_path",
        "output_dir": "output_dir",
        "log_dir": "log_dir",
        "artifact_dir": "artifact_dir",
        "tesseract": "tesseract_path",
        "page_concurrency": "page_concurrency",
        "image_concurrency": "image_concurrency",
        "ocr_workers": "ocr_workers",
        "fsn_deadline": "fsn_deadline_seconds",
        "retry_count": "retry_count",
        "log_level": "log_level",
        "sample_size": "sample_size",
        "seed": "sample_seed",
    }
    overrides: dict[str, Any] = {}
    if args.command == "probe" and args.config is None:
        probe_fsn = normalize_fsn(args.fsn)
        probe_root = Path("probes") / probe_fsn
        if getattr(args, "state_db", None) is None:
            overrides["state_db_path"] = Path("state") / probe_root / "checkpoint.db"
        if getattr(args, "output_dir", None) is None:
            overrides["output_dir"] = Path("output") / probe_root
        if getattr(args, "log_dir", None) is None:
            overrides["log_dir"] = Path("logs") / probe_root
        if getattr(args, "artifact_dir", None) is None:
            overrides["artifact_dir"] = Path("artifacts") / probe_root
    for argument, setting in mapping.items():
        value = getattr(args, argument, None)
        if value is not None:
            overrides[setting] = value
    if getattr(args, "positive", None) is not None:
        overrides["positive_sample_path"] = args.positive
    if getattr(args, "headed", False):
        overrides["headless"] = False
    full_run = getattr(args, "full_run", None)
    confirmation = getattr(args, "confirm_full_run", None)
    if full_run is not None or confirmation is not None:
        overrides["full_run"] = base.full_run if full_run is None else full_run
        overrides["confirm_full_run"] = (
            base.confirm_full_run if confirmation is None else confirmation
        )
    return base.with_overrides(**overrides)


def _inspection(dataset: InputDataset) -> dict[str, Any]:
    counts = Counter(row.normalized_fsn for row in dataset.rows if row.normalized_fsn)
    return {
        "path": str(dataset.path),
        "sha256": dataset.workbook_sha256,
        "sheet_names_inspected": [dataset.sheet_name],
        "selected_sheet": dataset.sheet_name,
        "headers": list(dataset.headers),
        "data_rows": len(dataset.rows),
        "unique_valid_fsns": len(dataset.unique_fsns),
        "duplicates": dataset.duplicate_count,
        "duplicate_values": {fsn: count for fsn, count in counts.items() if count > 1},
        "empty_rows": dataset.empty_count,
        "invalid_rows": dataset.invalid_count,
        "leading_or_trailing_whitespace_rows": sum(
            1 for row in dataset.rows if row.original_fsn != row.original_fsn.strip()
        ),
        "first_rows": [
            {"row": row.row_number, "fsn": row.normalized_fsn} for row in dataset.rows[:12]
        ],
    }


def _bind(
    store: StateStore, dataset: InputDataset, config: AppConfig, detector: OCRDetector
) -> None:
    store.bind_input(
        dataset,
        run_configuration_fingerprint=config.semantic_fingerprint(),
        application_version=__version__,
        ocr_version=detector.fingerprint,
        extraction_adapter_version=EXTRACTION_ADAPTER_VERSION,
    )


async def _execute(
    config: AppConfig,
    store: StateStore,
    detector: OCRDetector,
    selection: tuple[SelectionRecord, ...],
    *,
    command: str,
    sample_seed: int | None = None,
    max_attempts: int | None = None,
    export_during_run: bool = True,
) -> RunReport:
    # Imported lazily so deterministic commands do not require a browser launch.
    from .browser_fallback import BrowserFallback

    logger = configure_logging(config.log_dir, config.log_level)
    async with (
        FlipkartClient(config) as page_client,
        ImageFetcher(config) as image_fetcher,
        BrowserFallback(config) as browser,
    ):
        pipeline = Pipeline(
            config,
            store,
            page_client,
            image_fetcher,
            detector,
            gallery_extractor=FlipkartGalleryExtractor(config),
            browser_fallback=browser,
            checkpoint_exporter=(
                (lambda: export_results(store, output_dir=config.output_dir))
                if export_during_run
                else None
            ),
            logger=logger,
        )
        return await pipeline.run(
            (item.fsn for item in selection),
            selection=selection,
            command=command,
            sample_seed=sample_seed,
            max_attempts=max_attempts,
        )


def _persist_scope(
    store: StateStore,
    selection: tuple[SelectionRecord, ...],
    *,
    command: str,
    seed: int | None,
    max_attempts: int,
) -> None:
    store.set_metadata(
        _SCOPE_METADATA_KEY,
        json.dumps(
            {
                "command": command,
                "seed": seed,
                "max_attempts": max_attempts,
                "selection": [
                    {
                        "fsn": item.fsn,
                        "input_row_number": item.input_row_number,
                        "source": item.source,
                    }
                    for item in selection
                ],
            },
            sort_keys=True,
        ),
    )


@dataclass(frozen=True, slots=True)
class _RunScope:
    selection: tuple[SelectionRecord, ...]
    command: str
    seed: int | None
    max_attempts: int | None


def _stored_scope(store: StateStore) -> _RunScope | None:
    value = store.get_metadata(_SCOPE_METADATA_KEY)
    if value is None:
        return None
    try:
        payload = json.loads(value)
        return _RunScope(
            selection=tuple(
                SelectionRecord(
                    fsn=str(item["fsn"]),
                    input_row_number=item.get("input_row_number"),
                    source=str(item.get("source", "workbook")),
                )
                for item in payload["selection"]
            ),
            command=str(payload.get("command", "run")),
            seed=payload.get("seed"),
            max_attempts=(
                None if payload.get("max_attempts") is None else int(payload["max_attempts"])
            ),
        )
    except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
        raise ValueError("Checkpoint active run scope is malformed") from exc


def _finish_run(
    config: AppConfig,
    store: StateStore,
    dataset: InputDataset | None,
    report: RunReport,
) -> tuple[dict[str, Path], ExportArtifacts | None]:
    artifacts = write_run_artifacts(config, report)
    projection = None
    if dataset is not None:
        assert_source_unchanged(dataset)
        projection = export_results(store, dataset, output_dir=config.output_dir)
    return artifacts, projection


def _attempt_interrupted_export(
    config: AppConfig, store: StateStore, dataset: InputDataset
) -> None:
    """Best-effort projection of committed state without masking Ctrl+C."""

    try:
        assert_source_unchanged(dataset)
        export_results(store, dataset, output_dir=config.output_dir)
        print(
            "Interrupted; a final partial Excel projection was written from committed state.",
            file=sys.stderr,
        )
    except Exception as exc:
        print(
            f"Interrupted; final Excel projection failed ({type(exc).__name__}: {exc}). "
            "Committed SQLite state remains resumable.",
            file=sys.stderr,
        )


def _print_run_result(
    report: RunReport, artifacts: dict[str, Path], projection: ExportArtifacts | None
) -> None:
    value: dict[str, Any] = {
        "run_id": report.run_id,
        "selected_fsns": [item.fsn for item in report.selection],
        "status_counts": report.status_counts,
        "timing_statistics_seconds": report.timing_statistics,
        "artifacts": {key: str(path) for key, path in artifacts.items()},
    }
    if projection is not None:
        value["excel"] = {
            "definitive": projection.definitive,
            "rows": projection.row_count,
            "unresolved": projection.unresolved_count,
            "results": str(projection.results_path),
            "unresolved_report": (
                str(projection.unresolved_path) if projection.unresolved_path else None
            ),
        }
    print(json.dumps(value, indent=2, sort_keys=True))


def _run_bound_selection(
    config: AppConfig,
    dataset: InputDataset,
    selection: tuple[SelectionRecord, ...],
    *,
    command: str,
    seed: int | None,
    max_attempts: int | None = None,
) -> int:
    config.ensure_directories()
    detector = OCRDetector(config, tesseract_path=config.tesseract_path)
    with ProcessLock(config.state_db_path), StateStore(config.state_db_path) as store:
        _bind(store, dataset, config, detector)
        effective_max_attempts = max_attempts or config.retry_count + 1
        _persist_scope(
            store,
            selection,
            command=command,
            seed=seed,
            max_attempts=effective_max_attempts,
        )
        try:
            report = asyncio.run(
                _execute(
                    config,
                    store,
                    detector,
                    selection,
                    command=command,
                    sample_seed=seed,
                    max_attempts=effective_max_attempts,
                )
            )
        except KeyboardInterrupt:
            _attempt_interrupted_export(config, store, dataset)
            raise
        artifacts, projection = _finish_run(config, store, dataset, report)
        _print_run_result(report, artifacts, projection)
    return 0


def _command_inspect(args: argparse.Namespace, config: AppConfig) -> int:
    dataset = load_input_workbook(config.input_path, sheet_name=args.sheet)
    print(json.dumps(_inspection(dataset), indent=2, sort_keys=True))
    return 0


def _command_validate_ocr(args: argparse.Namespace, config: AppConfig) -> int:
    detector = OCRDetector(config, tesseract_path=config.tesseract_path)
    positive = detector.detect(config.positive_sample_path)
    payload: dict[str, Any] = {
        "positive_path": str(config.positive_sample_path),
        "positive": positive.to_dict(),
        "negative": None,
        "negative_note": "No genuine negative image was supplied; no negative claim was fabricated.",
    }
    success = positive.detected
    if args.negative is not None:
        negative = detector.detect(args.negative)
        payload["negative"] = negative.to_dict()
        payload["negative_path"] = str(args.negative)
        payload["negative_note"] = None
        success = success and not negative.detected
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0 if success else 2


def _command_probe(args: argparse.Namespace, config: AppConfig) -> int:
    fsn = normalize_fsn(args.fsn)
    config.ensure_directories()
    detector = OCRDetector(config, tesseract_path=config.tesseract_path)
    selection = (SelectionRecord(fsn, None, "supplementary_probe"),)
    with ProcessLock(config.state_db_path), StateStore(config.state_db_path) as store:
        if store.get_bound_input() is not None:
            raise ValueError("Probe requires an isolated checkpoint without a workbook manifest")
        provenance = json.dumps(
            {
                "application_version": __version__,
                "config_fingerprint": config.semantic_fingerprint(),
                "extraction_adapter_version": EXTRACTION_ADAPTER_VERSION,
                "fsn": fsn,
                "ocr_fingerprint": detector.fingerprint,
            },
            sort_keys=True,
        )
        stored_provenance = store.get_metadata(_PROBE_METADATA_KEY)
        if stored_provenance is None and store.list_jobs():
            raise ValueError("Legacy probe checkpoint lacks provenance; use a fresh state DB")
        if stored_provenance is not None and stored_provenance != provenance:
            raise ValueError("Probe checkpoint provenance is incompatible with this run")
        store.set_metadata(_PROBE_METADATA_KEY, provenance)
        store.seed_jobs([fsn])
        report = asyncio.run(
            _execute(
                config,
                store,
                detector,
                selection,
                command="probe",
                export_during_run=False,
            )
        )
        artifacts, projection = _finish_run(config, store, None, report)
        _print_run_result(report, artifacts, projection)
    return 0


def _command_sample(args: argparse.Namespace, config: AppConfig) -> int:
    if config.sample_size > config.development_limit:
        raise ValueError(
            f"Sample size exceeds the hard development limit {config.development_limit}"
        )
    dataset = load_input_workbook(config.input_path, sheet_name=args.sheet)
    selection = select_deterministic_sample(
        dataset, size=config.sample_size, seed=config.sample_seed
    )
    return _run_bound_selection(
        config,
        dataset,
        selection,
        command="sample",
        seed=config.sample_seed,
    )


def _command_run(args: argparse.Namespace, config: AppConfig) -> int:
    dataset = load_input_workbook(config.input_path, sheet_name=args.sheet)
    scope: _RunScope | None = None
    if args.resume:
        if args.limit is not None:
            raise ValueError("--resume and --limit are mutually exclusive")
        if not config.state_db_path.exists():
            raise ValueError("No durable bounded run scope exists to resume")
        with StateStore(config.state_db_path) as store:
            scope = _stored_scope(store)
        selection = () if scope is None else scope.selection
        if not selection or scope is None:
            raise ValueError("No durable bounded run scope exists to resume")
        if len(selection) > config.development_limit and not (
            config.full_run and config.confirm_full_run
        ):
            raise ValueError("A full scope still requires both full-run confirmation flags")
    elif args.limit is not None:
        if args.limit <= 0 or args.limit > config.development_limit:
            raise ValueError(f"--limit must be between 1 and {config.development_limit}")
        selection = tuple(
            SelectionRecord(fsn, _first_row(dataset, fsn))
            for fsn in dataset.unique_fsns[: args.limit]
        )
    elif config.full_run and config.confirm_full_run:
        selection = tuple(
            SelectionRecord(fsn, _first_row(dataset, fsn)) for fsn in dataset.unique_fsns
        )
    else:
        raise ValueError(
            f"Input has {len(dataset.unique_fsns)} unique FSNs; use --limit <= "
            f"{config.development_limit}, --resume, or both full-run confirmation flags"
        )
    return _run_bound_selection(
        config,
        dataset,
        selection,
        command="run" if scope is None else scope.command,
        seed=None if scope is None else scope.seed,
        max_attempts=None if scope is None else scope.max_attempts,
    )


def _first_row(dataset: InputDataset, fsn: str) -> int:
    return next(row.row_number for row in dataset.rows if row.normalized_fsn == fsn)


def _command_retry(args: argparse.Namespace, config: AppConfig) -> int:
    config.ensure_directories()
    detector = OCRDetector(config, tesseract_path=config.tesseract_path)
    with ProcessLock(config.state_db_path), StateStore(config.state_db_path) as store:
        dataset = store.get_bound_input()
        if dataset is None:
            raise ValueError(
                "Checkpoint has no bound input; retry-failed cannot determine row order"
            )
        assert_source_unchanged(dataset)
        _bind(store, dataset, config, detector)
        jobs = store.list_jobs({JobStatus.RETRYABLE_ERROR, JobStatus.PARTIAL})
        selection = tuple(SelectionRecord(job.fsn, _first_row(dataset, job.fsn)) for job in jobs)
        if not selection:
            print(json.dumps({"retried": 0, "message": "No retryable jobs"}, indent=2))
            return 0
        if len(selection) > config.development_limit and not (
            config.full_run and config.confirm_full_run
        ):
            raise ValueError("Retry scope exceeds development limit; confirm a full run")
        max_attempts = max(job.attempts for job in jobs) + config.retry_count + 1
        _persist_scope(
            store,
            selection,
            command="retry-failed",
            seed=None,
            max_attempts=max_attempts,
        )
        try:
            report = asyncio.run(
                _execute(
                    config,
                    store,
                    detector,
                    selection,
                    command="retry-failed",
                    max_attempts=max_attempts,
                )
            )
        except KeyboardInterrupt:
            _attempt_interrupted_export(config, store, dataset)
            raise
        artifacts, projection = _finish_run(config, store, dataset, report)
        _print_run_result(report, artifacts, projection)
    return 0


def _command_export(config: AppConfig) -> int:
    config.ensure_directories()
    with ProcessLock(config.state_db_path), StateStore(config.state_db_path) as store:
        result = export_results(store, output_dir=config.output_dir)
    print(
        json.dumps(
            {
                "definitive": result.definitive,
                "rows": result.row_count,
                "unresolved": result.unresolved_count,
                "results": str(result.results_path),
                "unresolved_report": str(result.unresolved_path)
                if result.unresolved_path
                else None,
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        config = _config(args)
        handlers = {
            "inspect-input": _command_inspect,
            "validate-ocr": _command_validate_ocr,
            "probe": _command_probe,
            "sample": _command_sample,
            "run": _command_run,
            "retry-failed": _command_retry,
        }
        if args.command == "export":
            return _command_export(config)
        return handlers[args.command](args, config)
    except KeyboardInterrupt:
        print("Interrupted; committed SQLite state remains resumable.", file=sys.stderr)
        return 130
    except (OSError, RuntimeError, ValueError, sqlite3.Error) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    finally:
        close_logging()


if __name__ == "__main__":
    raise SystemExit(main())
