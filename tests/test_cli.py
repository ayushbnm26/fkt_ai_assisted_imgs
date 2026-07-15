from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import flipkart_ai_assisted.cli as cli
from flipkart_ai_assisted.config import AppConfig
from flipkart_ai_assisted.exporter import ExportArtifacts
from flipkart_ai_assisted.models import ErrorCode, InputDataset, InputRow, JobStatus
from flipkart_ai_assisted.reports import FSNRunReport, RunReport, SelectionRecord
from flipkart_ai_assisted.state_store import StateStore, StateStoreError


def _dataset(tmp_path: Path, fsns: tuple[str, ...] = ("FSN0001", "FSN0002")) -> InputDataset:
    return InputDataset(
        path=tmp_path / "input.xlsx",
        workbook_sha256="f" * 64,
        sheet_name="Sheet1",
        headers=("FSN",),
        rows=tuple(InputRow(index + 2, fsn, fsn) for index, fsn in enumerate(fsns)),
        unique_fsns=fsns,
        duplicate_count=0,
        empty_count=0,
        invalid_count=0,
    )


def test_probe_defaults_to_an_isolated_fsn_scoped_checkpoint() -> None:
    args = cli._parser().parse_args(["probe", "--fsn", "MATEFGWNWFGUHRX2"])
    config = cli._config(args)

    assert config.state_db_path == Path("state/probes/MATEFGWNWFGUHRX2/checkpoint.db")
    assert config.output_dir == Path("output/probes/MATEFGWNWFGUHRX2")


def test_sample_include_fsn_is_repeatable_normalized_and_keeps_fixed_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path, tuple(f"FSN{i:04d}" for i in range(1, 9)))
    args = cli._parser().parse_args(
        [
            "sample",
            "--sample-size",
            "6",
            "--seed",
            "9",
            "--include-fsn",
            " fsn0008 ",
            "--include-fsn",
            "FSN0007",
            "--include-fsn",
            "fsn0008",
        ]
    )
    captured: dict[str, object] = {}

    def fake_run(
        config: AppConfig,
        loaded: InputDataset,
        selection: tuple[SelectionRecord, ...],
        **kwargs: object,
    ) -> int:
        captured.update(config=config, loaded=loaded, selection=selection, kwargs=kwargs)
        return 0

    monkeypatch.setattr(cli, "load_input_workbook", lambda *_args, **_kwargs: dataset)
    monkeypatch.setattr(cli, "_run_bound_selection", fake_run)
    config = cli._config(args).with_overrides(input_path=dataset.path)

    assert cli._command_sample(args, config) == 0
    selection = captured["selection"]
    assert isinstance(selection, tuple)
    assert [item.fsn for item in selection] == [
        "FSN0001",
        "FSN0002",
        "FSN0003",
        "FSN0004",
        "FSN0007",
        "FSN0008",
    ]
    assert captured["kwargs"] == {"command": "sample", "seed": 9}


def test_resume_precedes_full_config_and_restores_absolute_attempt_ceiling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path)
    database = tmp_path / "checkpoint.db"
    selected = (SelectionRecord("FSN0002", 3, "workbook"),)
    with StateStore(database) as store:
        cli._persist_scope(
            store,
            selected,
            command="retry-failed",
            seed=123,
            max_attempts=7,
        )

    captured: dict[str, object] = {}

    def fake_run(
        config: AppConfig,
        loaded: InputDataset,
        selection: tuple[SelectionRecord, ...],
        **kwargs: object,
    ) -> int:
        captured.update(selection=selection, kwargs=kwargs, loaded=loaded, config=config)
        return 0

    monkeypatch.setattr(cli, "load_input_workbook", lambda *_args, **_kwargs: dataset)
    monkeypatch.setattr(cli, "_run_bound_selection", fake_run)
    config = AppConfig(
        input_path=dataset.path,
        state_db_path=database,
        full_run=True,
        confirm_full_run=True,
    )
    args = SimpleNamespace(sheet=None, resume=True, limit=None)

    assert cli._command_run(args, config) == 0
    assert captured["selection"] == selected
    assert captured["kwargs"] == {
        "command": "retry-failed",
        "seed": 123,
        "max_attempts": 7,
    }


def test_resume_and_limit_are_rejected_as_conflicting_modes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path)
    monkeypatch.setattr(cli, "load_input_workbook", lambda *_args, **_kwargs: dataset)
    args = SimpleNamespace(sheet=None, resume=True, limit=1)

    with pytest.raises(ValueError, match="mutually exclusive"):
        cli._command_run(args, AppConfig(input_path=dataset.path))


def test_keyboard_interrupt_attempts_export_inside_checkpoint_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path, ("FSN0001",))
    config = AppConfig(
        input_path=dataset.path,
        state_db_path=tmp_path / "checkpoint.db",
        output_dir=tmp_path / "output",
        log_dir=tmp_path / "logs",
        artifact_dir=tmp_path / "artifacts",
    )
    calls: list[Path] = []

    class FakeDetector:
        fingerprint = "detector"

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

    async def interrupted(*_args: object, **_kwargs: object) -> object:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "OCRDetector", FakeDetector)
    monkeypatch.setattr(cli, "_bind", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_execute", interrupted)
    monkeypatch.setattr(
        cli,
        "_attempt_interrupted_export",
        lambda current, *_args: calls.append(current.state_db_path),
    )

    with pytest.raises(KeyboardInterrupt):
        cli._run_bound_selection(
            config,
            dataset,
            (SelectionRecord("FSN0001", 2, "workbook"),),
            command="sample",
            seed=1,
        )

    assert calls == [config.state_db_path]


def test_second_pass_selection_excludes_access_controls_and_identity_conflicts(
    tmp_path: Path,
) -> None:
    failures = (
        ("UNATTEMPTED", None),
        ("TIMEOUT", ErrorCode.PAGE_TIMEOUT),
        ("GALLERY", ErrorCode.GALLERY_NOT_FOUND),
        ("MISMATCH", ErrorCode.PRODUCT_ID_MISMATCH),
        ("CAPTCHA", ErrorCode.CAPTCHA_DETECTED),
        ("FORBIDDEN", ErrorCode.HTTP_403),
        ("THROTTLED", ErrorCode.HTTP_429),
        ("IMAGE_FORBIDDEN", ErrorCode.IMAGE_HTTP_ERROR),
        ("IMAGE_THROTTLED", ErrorCode.IMAGE_HTTP_ERROR),
        ("IMAGE_SERVER_ERROR", ErrorCode.IMAGE_HTTP_ERROR),
    )
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.seed_jobs(fsn for fsn, _ in failures)
        for fsn, code in failures:
            if code is None:
                continue
            assert store.claim_job(fsn) is not None
            http_status = {
                "IMAGE_FORBIDDEN": 403,
                "IMAGE_THROTTLED": 429,
                "IMAGE_SERVER_ERROR": 503,
            }.get(fsn)
            store.fail_job(
                fsn,
                JobStatus.BLOCKED,
                code,
                "first pass unresolved",
                retryable=False,
                details={"http_status": http_status} if http_status is not None else None,
            )
        selection = tuple(
            SelectionRecord(fsn, index + 2) for index, (fsn, _) in enumerate(failures)
        )

        assert cli._safe_second_pass_fsns(selection, store.result_map()) == (
            "UNATTEMPTED",
            "TIMEOUT",
            "GALLERY",
            "IMAGE_SERVER_ERROR",
        )


def test_retry_failed_uses_controlled_second_pass_and_preserves_scope(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dataset = _dataset(tmp_path)
    config = AppConfig(
        input_path=dataset.path,
        state_db_path=tmp_path / "checkpoint.db",
        output_dir=tmp_path / "output",
        log_dir=tmp_path / "logs",
        artifact_dir=tmp_path / "artifacts",
        page_concurrency=4,
        image_concurrency=4,
        ocr_workers=2,
    )
    scope = tuple(SelectionRecord(fsn, index + 2) for index, fsn in enumerate(dataset.unique_fsns))
    with StateStore(config.state_db_path) as store:
        store.bind_input(dataset)
        cli._persist_scope(store, scope, command="sample", seed=7, max_attempts=2)
        for fsn, code in (
            ("FSN0001", ErrorCode.GALLERY_NOT_FOUND),
            ("FSN0002", ErrorCode.PRODUCT_ID_MISMATCH),
        ):
            assert store.claim_job(fsn) is not None
            store.fail_job(
                fsn,
                JobStatus.BLOCKED,
                code,
                "first pass unresolved",
                retryable=False,
            )

    class FakeDetector:
        fingerprint = "detector"

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

    async def fake_execute(
        current: AppConfig,
        store: StateStore,
        _detector: object,
        selection: tuple[SelectionRecord, ...],
        *,
        command: str,
        **_kwargs: object,
    ) -> RunReport:
        assert current.page_concurrency == 2
        assert current.image_concurrency == 2
        assert current.ocr_workers == 1
        assert command == "retry-failed:controlled-second-pass"
        assert tuple(item.fsn for item in selection) == ("FSN0001",)
        assert store.get_job("FSN0001").status is JobStatus.PENDING  # type: ignore[union-attr]
        assert store.get_job("FSN0002").status is JobStatus.BLOCKED  # type: ignore[union-attr]
        assert store.claim_job("FSN0001") is not None
        completed = store.complete_job("FSN0001", JobStatus.NO)
        return RunReport(
            run_id="controlled-retry",
            command=command,
            started_at_utc="2026-07-15T04:00:00+00:00",
            ended_at_utc="2026-07-15T04:00:01+00:00",
            elapsed_seconds=0.01,
            sample_seed=None,
            selection=selection,
            fsns=(
                FSNRunReport(
                    fsn=completed.fsn,
                    status=completed.status.value,
                    definitive=True,
                    attempts=completed.attempts,
                    elapsed_seconds=0.01,
                ),
            ),
        )

    monkeypatch.setattr(cli, "assert_source_unchanged", lambda _dataset: None)
    monkeypatch.setattr(cli, "OCRDetector", FakeDetector)
    monkeypatch.setattr(cli, "_bind", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(cli, "_execute", fake_execute)
    monkeypatch.setattr(cli, "_finish_run", lambda *_args, **_kwargs: ({}, None))
    monkeypatch.setattr(cli, "_print_run_result", lambda *_args, **_kwargs: None)

    assert cli._command_retry(SimpleNamespace(), config) == 0
    with StateStore(config.state_db_path) as store:
        stored_scope = cli._stored_scope(store)
        assert stored_scope is not None
        assert stored_scope.selection == scope
        assert store.get_job("FSN0001").status is JobStatus.NO  # type: ignore[union-attr]
        assert store.get_job("FSN0002").status is JobStatus.BLOCKED  # type: ignore[union-attr]


def test_retry_timestamp_must_come_from_the_original_dated_checkpoint(tmp_path: Path) -> None:
    dated = tmp_path / "state" / "runs" / "20260715T093000+0530" / "checkpoint.db"
    legacy = tmp_path / "state" / "checkpoint.db"

    assert cli._checkpoint_run_timestamp(dated) == "20260715T093000+0530"
    with pytest.raises(ValueError, match="dated daily checkpoint"):
        cli._checkpoint_run_timestamp(legacy)


def test_daily_run_uses_fresh_jobs_imports_only_cache_and_retries_safe_failures(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamp = "20260715T093000+0530"
    previous_timestamp = "20260714T093000+0530"
    dataset = _dataset(tmp_path)
    config = AppConfig(
        input_path=dataset.path,
        state_db_path=tmp_path / "state" / "checkpoint.db",
        output_dir=tmp_path / "output",
        log_dir=tmp_path / "logs",
        artifact_dir=tmp_path / "artifacts",
    )
    previous = config.state_db_path.parent / "runs" / previous_timestamp / config.state_db_path.name
    image_sha256 = "b" * 64
    with StateStore(previous) as store:
        store.put_ocr_cache(
            image_sha256,
            "detector-v2",
            False,
            {"raw_text": "ordinary product"},
        )
    # This stale definitive result must be ignored by the fresh dated checkpoint.
    with StateStore(config.state_db_path) as stale:
        stale.seed_jobs(("FSN0001",))
        assert stale.claim_job("FSN0001") is not None
        stale.complete_job("FSN0001", JobStatus.NO)

    detector_configs: list[AppConfig] = []

    class FakeDetector:
        fingerprint = "detector-v2"

        def __init__(self, current: AppConfig, **_kwargs: object) -> None:
            detector_configs.append(current)

    commands: list[str] = []

    async def fake_execute(
        current: AppConfig,
        store: StateStore,
        _detector: object,
        selection: tuple[SelectionRecord, ...],
        *,
        command: str,
        **_kwargs: object,
    ) -> RunReport:
        commands.append(command)
        cached = store.get_ocr_cache(image_sha256, "detector-v2")
        assert cached is not None
        if command.endswith("first-pass"):
            assert all(store.get_job(item.fsn).status is JobStatus.PENDING for item in selection)  # type: ignore[union-attr]
            assert store.claim_job("FSN0001") is not None
            store.complete_job("FSN0001", JobStatus.YES)
            assert store.claim_job("FSN0002") is not None
            store.fail_job(
                "FSN0002",
                JobStatus.RETRYABLE_ERROR,
                ErrorCode.PAGE_TIMEOUT,
                "request and browser timed out",
                retryable=True,
            )
        else:
            assert tuple(item.fsn for item in selection) == ("FSN0002",)
            assert store.get_job("FSN0001").status is JobStatus.YES  # type: ignore[union-attr]
            assert store.get_job("FSN0002").status is JobStatus.PENDING  # type: ignore[union-attr]
            assert store.claim_job("FSN0002") is not None
            store.complete_job("FSN0002", JobStatus.NO)
        reports = tuple(
            FSNRunReport(
                fsn=item.fsn,
                status=store.get_job(item.fsn).status.value,  # type: ignore[union-attr]
                definitive=store.get_job(item.fsn).definitive,  # type: ignore[union-attr]
                attempts=store.get_job(item.fsn).attempts,  # type: ignore[union-attr]
                elapsed_seconds=0.01,
            )
            for item in selection
        )
        return RunReport(
            run_id=f"run-{len(commands)}",
            command=command,
            started_at_utc="2026-07-15T04:00:00+00:00",
            ended_at_utc="2026-07-15T04:00:01+00:00",
            elapsed_seconds=0.01,
            sample_seed=None,
            selection=selection,
            fsns=reports,
        )

    def fake_export(
        store: StateStore,
        _dataset: InputDataset,
        *,
        output_root: Path,
        run_timestamp: str,
        timezone: str,
    ) -> ExportArtifacts:
        assert run_timestamp == timestamp
        assert timezone == "Asia/Kolkata"
        assert store.get_job("FSN0001").status is JobStatus.YES  # type: ignore[union-attr]
        assert store.get_job("FSN0002").status is JobStatus.NO  # type: ignore[union-attr]
        run_dir = Path(output_root) / "runs" / run_timestamp
        return ExportArtifacts(
            definitive=True,
            row_count=2,
            unresolved_count=0,
            official_path=run_dir / "ai_assisted_results.xlsx",
            yes_only_path=run_dir / "ai_assisted_yes_only.xlsx",
            newly_detected_path=run_dir / "newly_detected_yes.xlsx",
            no_longer_detected_path=run_dir / "no_longer_detected_as_yes.xlsx",
            run_directory=run_dir,
            latest_directory=Path(output_root) / "latest",
        )

    monkeypatch.setattr(cli, "ist_run_timestamp", lambda _timezone: timestamp)
    monkeypatch.setattr(cli, "load_input_workbook", lambda *_args, **_kwargs: dataset)
    monkeypatch.setattr(cli, "assert_source_unchanged", lambda _dataset: None)
    monkeypatch.setattr(cli, "OCRDetector", FakeDetector)
    monkeypatch.setattr(cli, "_execute", fake_execute)
    monkeypatch.setattr(cli, "_write_daily_technical_artifacts", lambda *_args: {})
    monkeypatch.setattr(cli, "export_daily_results", fake_export)

    assert cli._command_daily_run(SimpleNamespace(sheet=None, limit=2), config) == 0

    current = cli._daily_state_path(config, timestamp)
    assert cli._resolve_checkpoint_path(config, explicit=False) == current.resolve()
    with StateStore(current) as store:
        assert store.get_job("FSN0001").status is JobStatus.YES  # type: ignore[union-attr]
        assert store.get_job("FSN0002").status is JobStatus.NO  # type: ignore[union-attr]
        assert store.get_metadata("ocr_cache_source_checkpoint") == str(previous.resolve())
    assert commands == ["daily-run:first-pass", "daily-run:second-pass"]
    assert len(detector_configs) == 2
    assert detector_configs[1].page_concurrency < detector_configs[0].page_concurrency


def test_daily_cache_import_failure_is_isolated_from_fresh_processing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    previous = tmp_path / "state" / "runs" / "20260714T090000+0530" / "checkpoint.db"
    previous.parent.mkdir(parents=True)
    previous.write_bytes(b"corrupt optional cache")

    def fail_import(_store: StateStore, _source: Path) -> int:
        raise StateStoreError("injected incompatible cache")

    monkeypatch.setattr(StateStore, "import_ocr_cache", fail_import)
    with StateStore(tmp_path / "current.db") as store:
        assert cli._import_previous_ocr_cache(store, previous) == 0
        assert store.get_metadata("ocr_cache_imported_entries") == "0"
        assert "injected incompatible cache" in (store.get_metadata("ocr_cache_import_error") or "")


def test_retry_unresolved_updates_the_original_daily_timestamp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamp = "20260715T093000+0530"
    dataset = _dataset(tmp_path)
    state_path = tmp_path / "state" / "runs" / timestamp / "checkpoint.db"
    config = AppConfig(
        input_path=dataset.path,
        state_db_path=state_path,
        output_dir=tmp_path / "output",
        log_dir=tmp_path / "logs",
        artifact_dir=tmp_path / "artifacts",
    )

    class FakeDetector:
        fingerprint = "detector-v2"

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

    full_scope = tuple(
        SelectionRecord(fsn, index + 2) for index, fsn in enumerate(dataset.unique_fsns)
    )
    with StateStore(state_path) as store:
        cli._bind(store, dataset, config, FakeDetector())  # type: ignore[arg-type]
        cli._persist_scope(store, full_scope, command="daily-run", seed=None, max_attempts=3)
        assert store.claim_job("FSN0001") is not None
        store.complete_job("FSN0001", JobStatus.YES)
        assert store.claim_job("FSN0002") is not None
        store.fail_job(
            "FSN0002",
            JobStatus.RETRYABLE_ERROR,
            ErrorCode.PAGE_TIMEOUT,
            "first pass timed out",
            retryable=True,
        )

    async def fake_execute(
        _config: AppConfig,
        store: StateStore,
        _detector: object,
        selection: tuple[SelectionRecord, ...],
        *,
        command: str,
        **_kwargs: object,
    ) -> RunReport:
        assert command == "retry-unresolved"
        assert tuple(item.fsn for item in selection) == ("FSN0002",)
        assert store.get_job("FSN0001").status is JobStatus.YES  # type: ignore[union-attr]
        assert store.get_job("FSN0002").status is JobStatus.PENDING  # type: ignore[union-attr]
        assert store.claim_job("FSN0002") is not None
        completed = store.complete_job("FSN0002", JobStatus.NO)
        return RunReport(
            run_id="retry-run",
            command=command,
            started_at_utc="2026-07-15T04:00:00+00:00",
            ended_at_utc="2026-07-15T04:00:01+00:00",
            elapsed_seconds=0.01,
            sample_seed=None,
            selection=selection,
            fsns=(
                FSNRunReport(
                    fsn=completed.fsn,
                    status=completed.status.value,
                    definitive=True,
                    attempts=completed.attempts,
                    elapsed_seconds=0.01,
                ),
            ),
        )

    exported_timestamps: list[str] = []

    def fake_export(
        _store: StateStore,
        _dataset: InputDataset,
        *,
        output_root: Path,
        run_timestamp: str,
        timezone: str,
    ) -> ExportArtifacts:
        exported_timestamps.append(run_timestamp)
        run_dir = Path(output_root) / "runs" / run_timestamp
        return ExportArtifacts(
            definitive=True,
            row_count=2,
            unresolved_count=0,
            official_path=run_dir / "ai_assisted_results.xlsx",
            yes_only_path=run_dir / "ai_assisted_yes_only.xlsx",
            newly_detected_path=run_dir / "newly_detected_yes.xlsx",
            no_longer_detected_path=run_dir / "no_longer_detected_as_yes.xlsx",
            run_directory=run_dir,
            latest_directory=Path(output_root) / "latest",
        )

    monkeypatch.setattr(cli, "assert_source_unchanged", lambda _dataset: None)
    monkeypatch.setattr(cli, "OCRDetector", FakeDetector)
    monkeypatch.setattr(cli, "_execute", fake_execute)
    monkeypatch.setattr(cli, "_write_daily_technical_artifacts", lambda *_args: {})
    monkeypatch.setattr(cli, "export_daily_results", fake_export)

    args = SimpleNamespace(state_db=state_path, fsns=None)
    assert cli._command_retry_unresolved(args, config) == 0
    assert exported_timestamps == [timestamp]
    with StateStore(state_path) as store:
        scope = cli._stored_scope(store)
        assert scope is not None
        assert scope.selection == full_scope


def test_retry_unresolved_republishes_original_day_when_no_work_remains(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    timestamp = "20260715T093000+0530"
    dataset = _dataset(tmp_path)
    state_path = tmp_path / "state" / "runs" / timestamp / "checkpoint.db"
    config = AppConfig(
        input_path=dataset.path,
        state_db_path=state_path,
        output_dir=tmp_path / "output",
        log_dir=tmp_path / "logs",
        artifact_dir=tmp_path / "artifacts",
    )
    scope = tuple(SelectionRecord(fsn, index + 2) for index, fsn in enumerate(dataset.unique_fsns))
    with StateStore(state_path) as store:
        store.bind_input(dataset)
        cli._persist_scope(store, scope, command="daily-run", seed=None, max_attempts=3)
        store.complete_job("FSN0001", JobStatus.YES)
        store.complete_job("FSN0002", JobStatus.NO)

    exported_timestamps: list[str] = []

    def fake_export(
        _store: StateStore,
        _dataset: InputDataset,
        *,
        output_root: Path,
        run_timestamp: str,
        timezone: str,
    ) -> ExportArtifacts:
        exported_timestamps.append(run_timestamp)
        run_dir = Path(output_root) / "runs" / run_timestamp
        return ExportArtifacts(
            definitive=True,
            row_count=2,
            unresolved_count=0,
            official_path=run_dir / "ai_assisted_results.xlsx",
            yes_only_path=run_dir / "ai_assisted_yes_only.xlsx",
            newly_detected_path=run_dir / "newly_detected_yes.xlsx",
            no_longer_detected_path=run_dir / "no_longer_detected_as_yes.xlsx",
            run_directory=run_dir,
            latest_directory=Path(output_root) / "latest",
        )

    monkeypatch.setattr(cli, "assert_source_unchanged", lambda _dataset: None)
    monkeypatch.setattr(
        cli,
        "OCRDetector",
        lambda *_args, **_kwargs: pytest.fail("No-work publication must not require OCR"),
    )
    monkeypatch.setattr(cli, "export_daily_results", fake_export)

    args = SimpleNamespace(state_db=state_path, fsns=None)
    assert cli._command_retry_unresolved(args, config) == 0
    assert exported_timestamps == [timestamp]
