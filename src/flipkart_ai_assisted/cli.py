"""Windows-compatible operator CLI for inspection, sampling, resume, and export."""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from . import __version__
from .config import AppConfig, load_config_file
from .evidence import EvidenceRepository
from .exporter import (
    OFFICIAL_FILENAME,
    YES_ONLY_FILENAME,
    ExportArtifacts,
    export_daily_results,
    export_results,
    ist_run_timestamp,
    validate_results_workbook,
)
from .flipkart_client import FlipkartClient, normalize_fsn
from .gallery_extractor import FlipkartGalleryExtractor
from .image_fetcher import ImageFetcher
from .input_loader import assert_source_unchanged, load_input_workbook
from .logging_setup import close_logging, configure_logging
from .models import ErrorCode, InputDataset, JobStatus
from .ocr_detector import OCRDetector, resize_image_long_edge
from .pipeline import Pipeline
from .reports import RunReport, SelectionRecord, write_run_artifacts
from .run_lock import ProcessLock
from .sampling import select_deterministic_sample
from .state_store import JobRecord, StateStore, StateStoreError

EXTRACTION_ADAPTER_VERSION = "flipkart-evidence-gallery-20260715-v3"
_SCOPE_METADATA_KEY = "active_run_scope"
_PROBE_METADATA_KEY = "probe_provenance"
_RUN_TIMESTAMP_PATTERN = re.compile(r"\d{8}T\d{6}[+-]\d{4}")
_SECOND_PASS_ERROR_CODES = frozenset(
    {
        ErrorCode.PAGE_TIMEOUT.value,
        ErrorCode.HTTP_5XX.value,
        ErrorCode.GALLERY_NOT_FOUND.value,
        ErrorCode.NO_PRODUCT_IMAGES.value,
        ErrorCode.PARTIAL_GALLERY.value,
        ErrorCode.IMAGE_DOWNLOAD_TIMEOUT.value,
        ErrorCode.IMAGE_HTTP_ERROR.value,
        ErrorCode.IMAGE_DECODE_FAILED.value,
        ErrorCode.OCR_TIMEOUT.value,
        ErrorCode.OCR_FAILED.value,
        ErrorCode.FSN_DEADLINE_EXCEEDED.value,
        ErrorCode.BROWSER_CRASH.value,
        ErrorCode.UNEXPECTED_ERROR.value,
    }
)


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
    sample.add_argument(
        "--include-fsn",
        action="append",
        dest="include_fsns",
        metavar="FSN",
        help="Force this workbook FSN into the bounded sample (repeatable)",
    )

    run = commands.add_parser("run", help="Run/resume a bounded selection or confirmed full input")
    _add_input(run)
    _add_runtime(run)
    run.add_argument("--resume", action="store_true", help="Resume the durable active scope")
    run.add_argument(
        "--limit",
        type=int,
        help="Process the first N unique FSNs (configured development_limit; hard ceiling 60)",
    )
    run.add_argument("--full-run", action="store_true", default=None)
    run.add_argument("--confirm-full-run", action="store_true", default=None)

    retry = commands.add_parser(
        "retry-failed",
        help="Conservatively retry safe unresolved jobs in a bounded checkpoint",
    )
    _add_runtime(retry)
    retry.add_argument("--full-run", action="store_true", default=None)
    retry.add_argument("--confirm-full-run", action="store_true", default=None)

    daily = commands.add_parser(
        "daily-run",
        help="Run a fresh dated snapshot, controlled second pass, and daily export",
    )
    _add_input(daily)
    _add_runtime(daily)
    daily.add_argument(
        "--limit",
        type=int,
        help="Bounded validation scope (configured development_limit; hard ceiling 60)",
    )
    daily.add_argument("--full-run", action="store_true", default=None)
    daily.add_argument("--confirm-full-run", action="store_true", default=None)

    retry_unresolved = commands.add_parser(
        "retry-unresolved",
        help="Retry the active scope's unresolved FSNs with conservative second-pass limits",
    )
    _add_runtime(retry_unresolved)
    retry_unresolved.add_argument(
        "--fsn",
        action="append",
        dest="fsns",
        help="Retry only this FSN (repeatable; default: unresolved active scope)",
    )
    retry_unresolved.add_argument("--full-run", action="store_true", default=None)
    retry_unresolved.add_argument("--confirm-full-run", action="store_true", default=None)

    validate_output = commands.add_parser(
        "validate-output",
        help="Validate latest or selected daily business workbooks against SQLite state",
    )
    validate_output.add_argument("--state-db", type=Path)
    validate_output.add_argument("--output-dir", type=Path)
    validate_output.add_argument(
        "--run-dir",
        type=Path,
        help="Business output directory (default: <output-dir>/latest)",
    )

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
    evidence_repository = EvidenceRepository(config)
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
            evidence_repository=evidence_repository,
            checkpoint_exporter=(
                (lambda: export_results(store, output_dir=config.output_dir))
                if export_during_run
                else None
            ),
            logger=logger,
        )
        report = await pipeline.run(
            (item.fsn for item in selection),
            selection=selection,
            command=command,
            sample_seed=sample_seed,
            max_attempts=max_attempts,
        )
    evidence_repository.finalize_review_pack(
        {fsn: record.status.excel_value for fsn, record in store.result_map().items()}
    )
    return report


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


def _attempt_interrupted_daily_export(
    config: AppConfig,
    store: StateStore,
    dataset: InputDataset,
    run_timestamp: str,
) -> None:
    """Best-effort three-value daily publication without masking Ctrl+C."""

    try:
        assert_source_unchanged(dataset)
        result = export_daily_results(
            store,
            dataset,
            output_root=config.output_dir,
            run_timestamp=run_timestamp,
            timezone=config.timezone,
        )
        print(
            "Interrupted; a complete three-value workbook was published from committed state "
            f"at {result.official_path}.",
            file=sys.stderr,
        )
    except Exception as exc:
        print(
            f"Interrupted; daily publication failed ({type(exc).__name__}: {exc}). "
            f"Committed SQLite state remains resumable at {config.state_db_path}.",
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
    moderate_image = resize_image_long_edge(
        config.positive_sample_path,
        config.moderate_image_size,
    )
    moderate = detector.detect(moderate_image)
    recovered = (
        moderate
        if moderate.detected
        else detector.detect(
            moderate_image,
            high_resolution_image=config.positive_sample_path,
        )
    )
    payload: dict[str, Any] = {
        "positive_path": str(config.positive_sample_path),
        "positive": positive.to_dict(),
        "operational_resolution_regression": {
            "moderate_long_edge_pixels": config.moderate_image_size,
            "moderate": moderate.to_dict(),
            "high_resolution_recovery_required": not moderate.detected,
            "final": recovered.to_dict(),
        },
        "negative": None,
        "negative_note": "No genuine negative image was supplied; no negative claim was fabricated.",
    }
    success = positive.detected and recovered.detected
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
    required_fsns = tuple(normalize_fsn(fsn) for fsn in (args.include_fsns or ()))
    selection = select_deterministic_sample(
        dataset,
        size=config.sample_size,
        seed=config.sample_seed,
        required_fsns=required_fsns,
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


def _daily_selection(
    args: argparse.Namespace,
    config: AppConfig,
    dataset: InputDataset,
) -> tuple[SelectionRecord, ...]:
    """Select a bounded validation scope or a doubly confirmed complete input."""

    limit = getattr(args, "limit", None)
    if limit is not None:
        if limit <= 0 or limit > config.development_limit:
            raise ValueError(f"--limit must be between 1 and {config.development_limit}")
        fsns = dataset.unique_fsns[:limit]
    elif config.full_run and config.confirm_full_run:
        fsns = dataset.unique_fsns
    else:
        raise ValueError(
            "daily-run requires --limit for a bounded validation run or both "
            "--full-run and --confirm-full-run for the complete input"
        )
    return tuple(SelectionRecord(fsn, _first_row(dataset, fsn)) for fsn in fsns)


def _daily_state_path(config: AppConfig, run_timestamp: str) -> Path:
    """Return a never-shared checkpoint path for one dated daily snapshot."""

    base = config.state_db_path.expanduser()
    return base.parent / "runs" / run_timestamp / base.name


def _checkpoint_run_timestamp(state_path: Path) -> str:
    """Recover the immutable daily identity encoded in a dated checkpoint path."""

    timestamp = state_path.parent.name
    if _RUN_TIMESTAMP_PATTERN.fullmatch(timestamp) is None:
        raise ValueError(
            "retry-unresolved requires a dated daily checkpoint at "
            "<state-dir>/runs/<IST_TIMESTAMP>/<database>"
        )
    return timestamp


def _previous_daily_checkpoint(config: AppConfig, run_timestamp: str) -> Path | None:
    """Find the newest earlier checkpoint eligible to seed exact-byte OCR cache."""

    base = config.state_db_path.expanduser().resolve()
    candidates = sorted(
        (
            path
            for path in (base.parent / "runs").glob(f"*/{base.name}")
            if path.is_file()
            and _RUN_TIMESTAMP_PATTERN.fullmatch(path.parent.name) is not None
            and path.parent.name < run_timestamp
        ),
        key=lambda path: path.parent.name,
        reverse=True,
    )
    return candidates[0] if candidates else None


def _import_previous_ocr_cache(store: StateStore, previous_checkpoint: Path | None) -> int:
    """Treat cross-day cache reuse as an optional optimization, never a run dependency."""

    if previous_checkpoint is None:
        return 0
    store.set_metadata("ocr_cache_source_checkpoint", str(previous_checkpoint))
    try:
        imported = store.import_ocr_cache(previous_checkpoint)
    except StateStoreError as exc:
        store.set_metadata(
            "ocr_cache_import_error",
            f"{type(exc).__name__}: {exc}"[:4096],
        )
        store.set_metadata("ocr_cache_imported_entries", "0")
        return 0
    store.set_metadata("ocr_cache_imported_entries", str(imported))
    return imported


def _resolve_checkpoint_path(config: AppConfig, *, explicit: bool) -> Path:
    """Resolve an explicit checkpoint or the newest dated daily checkpoint."""

    configured = config.state_db_path.expanduser().resolve()
    if explicit:
        if not configured.is_file():
            raise ValueError(f"Checkpoint database does not exist: {configured}")
        return configured
    daily_root = configured.parent / "runs"
    candidates = sorted(
        (path for path in daily_root.glob(f"*/{configured.name}") if path.is_file()),
        key=lambda path: path.parent.name,
        reverse=True,
    )
    if candidates:
        return candidates[0]
    if configured.is_file():
        return configured
    raise ValueError(
        f"No checkpoint exists at {configured} and no dated daily checkpoint was found"
    )


def _second_pass_config(config: AppConfig) -> AppConfig:
    """Use fresh clients with lower pressure and longer bounded transport waits."""

    return config.with_overrides(
        page_concurrency=max(1, config.page_concurrency // 2),
        image_concurrency=max(1, config.image_concurrency // 2),
        ocr_workers=max(1, config.ocr_workers // 2),
        connect_timeout_seconds=config.connect_timeout_seconds * 2,
        read_timeout_seconds=config.read_timeout_seconds * 2,
        image_timeout_seconds=config.image_timeout_seconds * 2,
        navigation_timeout_seconds=config.navigation_timeout_seconds * 2,
        gallery_timeout_seconds=config.gallery_timeout_seconds * 2,
        fsn_deadline_seconds=config.fsn_deadline_seconds * 2,
    )


def _extended_attempt_ceiling(
    store: StateStore,
    fsns: tuple[str, ...],
    retry_count: int,
) -> int:
    """Grant one complete additional pass without resetting attempt history."""

    attempts: list[int] = []
    for fsn in fsns:
        record = store.get_job(fsn)
        if record is None:
            raise ValueError(f"Checkpoint is missing selected FSN: {fsn}")
        attempts.append(record.attempts)
    if not attempts:
        raise ValueError("Cannot calculate an attempt ceiling for an empty selection")
    return max(attempts) + retry_count + 1


def _write_daily_technical_artifacts(config: AppConfig, report: RunReport) -> dict[str, Path]:
    """Keep technical reports outside the dated business-output hierarchy."""

    technical_config = config.with_overrides(output_dir=config.artifact_dir / "technical")
    return write_run_artifacts(technical_config, report)


def _expected_business_rows(
    dataset: InputDataset,
    store: StateStore,
) -> list[tuple[str, str]]:
    jobs = store.result_map()
    rows: list[tuple[str, str]] = []
    for row in dataset.rows:
        record = jobs.get(row.normalized_fsn) if row.normalized_fsn is not None else None
        rows.append(
            (
                row.original_fsn,
                "Can't Confirm" if record is None else record.status.excel_value,
            )
        )
    return rows


def _safe_second_pass_fsns(
    selection: tuple[SelectionRecord, ...],
    jobs: dict[str, JobRecord],
) -> tuple[str, ...]:
    """Select only transient technical failures for a controlled second pass."""

    def is_access_control_response(job: JobRecord) -> bool:
        """Recognize image-level access controls hidden by the generic error code."""

        if job.error_code != ErrorCode.IMAGE_HTTP_ERROR.value:
            return False
        raw_status = job.evidence.get("http_status")
        if not isinstance(raw_status, (int, str)):
            return False
        try:
            return int(raw_status) in {403, 429}
        except (TypeError, ValueError):
            return False

    return tuple(
        item.fsn
        for item in selection
        if not jobs[item.fsn].definitive
        and jobs[item.fsn].status is not JobStatus.IN_PROGRESS
        and not is_access_control_response(jobs[item.fsn])
        and (
            jobs[item.fsn].status is JobStatus.PENDING
            or jobs[item.fsn].error_code in _SECOND_PASS_ERROR_CODES
        )
    )


def _daily_result_payload(
    *,
    state_db: Path,
    reports: tuple[RunReport, ...],
    technical_artifacts: tuple[dict[str, Path], ...],
    projection: ExportArtifacts,
    requeued_count: int,
    imported_ocr_cache_entries: int = 0,
) -> dict[str, Any]:
    return {
        "state_db": str(state_db),
        "passes": [
            {
                "run_id": report.run_id,
                "command": report.command,
                "selected_fsns": len(report.selection),
                "status_counts": report.status_counts,
                "timing_statistics_seconds": report.timing_statistics,
                "technical_artifacts": {
                    key: str(path) for key, path in technical_artifacts[index].items()
                },
            }
            for index, report in enumerate(reports)
        ],
        "second_pass_requeued": requeued_count,
        "imported_ocr_cache_entries": imported_ocr_cache_entries,
        "excel": {
            "rows": projection.row_count,
            "unresolved": projection.unresolved_count,
            "results": str(projection.official_path),
            "yes_only": str(projection.yes_only_path),
            "newly_detected": str(projection.newly_detected_path),
            "no_longer_detected": str(projection.no_longer_detected_path),
            "comparison_available": projection.comparison_available,
            "run_directory": (
                None if projection.run_directory is None else str(projection.run_directory)
            ),
            "latest_directory": (
                None if projection.latest_directory is None else str(projection.latest_directory)
            ),
        },
    }


def _command_daily_run(args: argparse.Namespace, config: AppConfig) -> int:
    """Run one fresh page/gallery snapshot and a controlled unresolved second pass."""

    run_timestamp = ist_run_timestamp(config.timezone)
    state_path = _daily_state_path(config, run_timestamp).expanduser().resolve()
    previous_checkpoint = _previous_daily_checkpoint(config, run_timestamp)
    output_run_dir = config.output_dir.expanduser().resolve() / "runs" / run_timestamp
    if state_path.exists():
        raise ValueError(f"Fresh daily checkpoint already exists: {state_path}")
    if output_run_dir.exists():
        raise ValueError(f"Fresh daily output directory already exists: {output_run_dir}")

    daily_config = config.with_overrides(state_db_path=state_path)
    dataset = load_input_workbook(daily_config.input_path, sheet_name=args.sheet)
    selection = _daily_selection(args, daily_config, dataset)
    daily_config.ensure_directories()
    detector = OCRDetector(daily_config, tesseract_path=daily_config.tesseract_path)
    reports: list[RunReport] = []
    technical: list[dict[str, Path]] = []
    queued: tuple[str, ...] = ()
    imported_ocr_cache_entries = 0

    with ProcessLock(state_path), StateStore(state_path) as store:
        imported_ocr_cache_entries = _import_previous_ocr_cache(store, previous_checkpoint)
        _bind(store, dataset, daily_config, detector)
        first_max_attempts = daily_config.retry_count + 1
        _persist_scope(
            store,
            selection,
            command="daily-run",
            seed=None,
            max_attempts=first_max_attempts,
        )
        try:
            first_report = asyncio.run(
                _execute(
                    daily_config,
                    store,
                    detector,
                    selection,
                    command="daily-run:first-pass",
                    max_attempts=first_max_attempts,
                    export_during_run=False,
                )
            )
        except KeyboardInterrupt:
            _attempt_interrupted_daily_export(
                daily_config,
                store,
                dataset,
                run_timestamp,
            )
            raise
        reports.append(first_report)
        technical.append(_write_daily_technical_artifacts(daily_config, first_report))

        current = store.result_map()
        unresolved_fsns = _safe_second_pass_fsns(selection, current)
        queued = store.requeue_unresolved(unresolved_fsns)
        if queued:
            second_config = _second_pass_config(daily_config)
            second_detector = OCRDetector(
                second_config,
                tesseract_path=second_config.tesseract_path,
            )
            _bind(store, dataset, second_config, second_detector)
            by_fsn = {item.fsn: item for item in selection}
            second_selection = tuple(by_fsn[fsn] for fsn in queued)
            second_max_attempts = _extended_attempt_ceiling(
                store,
                queued,
                second_config.retry_count,
            )
            try:
                second_report = asyncio.run(
                    _execute(
                        second_config,
                        store,
                        second_detector,
                        second_selection,
                        command="daily-run:second-pass",
                        max_attempts=second_max_attempts,
                        export_during_run=False,
                    )
                )
            except KeyboardInterrupt:
                _attempt_interrupted_daily_export(
                    second_config,
                    store,
                    dataset,
                    run_timestamp,
                )
                raise
            reports.append(second_report)
            technical.append(_write_daily_technical_artifacts(second_config, second_report))

        assert_source_unchanged(dataset)
        projection = export_daily_results(
            store,
            dataset,
            output_root=daily_config.output_dir,
            run_timestamp=run_timestamp,
            timezone=daily_config.timezone,
        )
        payload = _daily_result_payload(
            state_db=state_path,
            reports=tuple(reports),
            technical_artifacts=tuple(technical),
            projection=projection,
            requeued_count=len(queued),
            imported_ocr_cache_entries=imported_ocr_cache_entries,
        )
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def _command_retry_unresolved(args: argparse.Namespace, config: AppConfig) -> int:
    """Retry only unresolved work from the durable active scope."""

    state_path = _resolve_checkpoint_path(
        config,
        explicit=getattr(args, "state_db", None) is not None,
    )
    retry_config = _second_pass_config(config.with_overrides(state_db_path=state_path))
    output_timestamp = _checkpoint_run_timestamp(state_path)
    retry_config.ensure_directories()

    with ProcessLock(state_path), StateStore(state_path) as store:
        store.reclaim_stale_in_progress(0)
        dataset = store.get_bound_input()
        if dataset is None:
            raise ValueError("Checkpoint has no bound input manifest")
        assert_source_unchanged(dataset)
        jobs = store.result_map()
        scope = _stored_scope(store)
        scoped = (
            scope.selection
            if scope is not None
            else tuple(
                SelectionRecord(job.fsn, _first_row(dataset, job.fsn))
                for job in jobs.values()
                if job.status is not JobStatus.PENDING
            )
        )
        by_fsn = {item.fsn: item for item in scoped}
        missing_scope = [item.fsn for item in scoped if item.fsn not in jobs]
        if missing_scope:
            raise ValueError(
                "Durable active scope references missing checkpoint FSN(s): "
                + ", ".join(missing_scope)
            )
        requested_values = getattr(args, "fsns", None)
        if requested_values:
            requested = tuple(dict.fromkeys(normalize_fsn(value) for value in requested_values))
            unknown = [fsn for fsn in requested if fsn not in jobs]
            if unknown:
                raise ValueError(f"Unknown checkpoint FSN(s): {', '.join(unknown)}")
            outside_scope = [fsn for fsn in requested if fsn not in by_fsn]
            if scope is not None and outside_scope:
                raise ValueError(
                    "Requested FSN(s) are outside the durable active scope: "
                    + ", ".join(outside_scope)
                )
            candidates = tuple(
                by_fsn.get(fsn, SelectionRecord(fsn, _first_row(dataset, fsn))) for fsn in requested
            )
        else:
            candidates = scoped
        eligible_fsns = set(_safe_second_pass_fsns(candidates, jobs))
        selection = tuple(item for item in candidates if item.fsn in eligible_fsns)
        if len(selection) > retry_config.development_limit and not (
            retry_config.full_run and retry_config.confirm_full_run
        ):
            raise ValueError(
                "Unresolved retry scope exceeds the development limit; both full-run "
                "confirmation flags are required"
            )
        if not selection:
            # A prior run may have committed every SQLite result and then lost
            # its publication to an interruption or locked destination. Export
            # is therefore useful recovery work even when no OCR retry remains.
            projection = export_daily_results(
                store,
                dataset,
                output_root=retry_config.output_dir,
                run_timestamp=output_timestamp,
                timezone=retry_config.timezone,
            )
            payload = _daily_result_payload(
                state_db=state_path,
                reports=(),
                technical_artifacts=(),
                projection=projection,
                requeued_count=0,
            )
            payload["message"] = "No safely retryable jobs; daily outputs were republished"
            print(json.dumps(payload, indent=2, sort_keys=True))
            return 0

        detector = OCRDetector(retry_config, tesseract_path=retry_config.tesseract_path)
        _bind(store, dataset, retry_config, detector)
        queued = store.requeue_unresolved(item.fsn for item in selection)
        selected_by_fsn = {item.fsn: item for item in selection}
        queued_selection = tuple(selected_by_fsn[fsn] for fsn in queued)
        max_attempts = _extended_attempt_ceiling(
            store,
            queued,
            retry_config.retry_count,
        )
        try:
            report = asyncio.run(
                _execute(
                    retry_config,
                    store,
                    detector,
                    queued_selection,
                    command="retry-unresolved",
                    max_attempts=max_attempts,
                    export_during_run=False,
                )
            )
        except KeyboardInterrupt:
            _attempt_interrupted_daily_export(
                retry_config,
                store,
                dataset,
                output_timestamp,
            )
            raise
        technical = _write_daily_technical_artifacts(retry_config, report)
        assert_source_unchanged(dataset)
        projection = export_daily_results(
            store,
            dataset,
            output_root=retry_config.output_dir,
            run_timestamp=output_timestamp,
            timezone=retry_config.timezone,
        )
        payload = _daily_result_payload(
            state_db=state_path,
            reports=(report,),
            technical_artifacts=(technical,),
            projection=projection,
            requeued_count=len(queued),
        )
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def _command_validate_output(args: argparse.Namespace, config: AppConfig) -> int:
    """Validate the mandatory full and Yes-only workbooks against SQLite state."""

    state_path = _resolve_checkpoint_path(
        config,
        explicit=getattr(args, "state_db", None) is not None,
    )
    output_directory = (
        args.run_dir.expanduser().resolve()
        if getattr(args, "run_dir", None) is not None
        else config.output_dir.expanduser().resolve() / "latest"
    )
    with ProcessLock(state_path), StateStore(state_path) as store:
        dataset = store.get_bound_input()
        if dataset is None:
            raise ValueError("Checkpoint has no bound input manifest")
        assert_source_unchanged(dataset)
        expected = _expected_business_rows(dataset, store)
        expected_yes = [row for row in expected if row[1] == "Yes"]
        full_path = output_directory / OFFICIAL_FILENAME
        yes_path = output_directory / YES_ONLY_FILENAME
        validate_results_workbook(
            full_path,
            expected,
            definitive=all(value in {"Yes", "No"} for _, value in expected),
        )
        validate_results_workbook(yes_path, expected_yes, definitive=True)
    print(
        json.dumps(
            {
                "valid": True,
                "state_db": str(state_path),
                "output_directory": str(output_directory),
                "rows": len(expected),
                "yes_rows": len(expected_yes),
            },
            indent=2,
            sort_keys=True,
        )
    )
    return 0


def _command_retry(args: argparse.Namespace, config: AppConfig) -> int:
    retry_config = _second_pass_config(config)
    retry_config.ensure_directories()
    with ProcessLock(retry_config.state_db_path), StateStore(retry_config.state_db_path) as store:
        store.reclaim_stale_in_progress(0)
        dataset = store.get_bound_input()
        if dataset is None:
            raise ValueError(
                "Checkpoint has no bound input; retry-failed cannot determine row order"
            )
        assert_source_unchanged(dataset)
        jobs = store.result_map()
        scope = _stored_scope(store)
        scoped = (
            scope.selection
            if scope is not None
            else tuple(
                SelectionRecord(fsn, _first_row(dataset, fsn))
                for fsn in dataset.unique_fsns
                if fsn in jobs
            )
        )
        missing_scope = [item.fsn for item in scoped if item.fsn not in jobs]
        if missing_scope:
            raise ValueError(
                "Durable active scope references missing checkpoint FSN(s): "
                + ", ".join(missing_scope)
            )
        eligible = set(_safe_second_pass_fsns(scoped, jobs))
        selection = tuple(item for item in scoped if item.fsn in eligible)
        if not selection:
            print(
                json.dumps(
                    {"retried": 0, "message": "No safely retryable unresolved jobs"},
                    indent=2,
                )
            )
            return 0
        if len(selection) > retry_config.development_limit and not (
            retry_config.full_run and retry_config.confirm_full_run
        ):
            raise ValueError("Retry scope exceeds development limit; confirm a full run")
        detector = OCRDetector(
            retry_config,
            tesseract_path=retry_config.tesseract_path,
        )
        _bind(store, dataset, retry_config, detector)
        queued = store.requeue_unresolved(item.fsn for item in selection)
        by_fsn = {item.fsn: item for item in selection}
        queued_selection = tuple(by_fsn[fsn] for fsn in queued)
        max_attempts = _extended_attempt_ceiling(
            store,
            queued,
            retry_config.retry_count,
        )
        try:
            report = asyncio.run(
                _execute(
                    retry_config,
                    store,
                    detector,
                    queued_selection,
                    command="retry-failed:controlled-second-pass",
                    max_attempts=max_attempts,
                )
            )
        except KeyboardInterrupt:
            _attempt_interrupted_export(retry_config, store, dataset)
            raise
        artifacts, projection = _finish_run(retry_config, store, dataset, report)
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
            "daily-run": _command_daily_run,
            "retry-unresolved": _command_retry_unresolved,
            "validate-output": _command_validate_output,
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
