from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

import flipkart_ai_assisted.cli as cli
from flipkart_ai_assisted.config import AppConfig
from flipkart_ai_assisted.models import InputDataset, InputRow
from flipkart_ai_assisted.reports import SelectionRecord
from flipkart_ai_assisted.state_store import StateStore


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
