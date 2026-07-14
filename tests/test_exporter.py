from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from openpyxl import load_workbook

import flipkart_ai_assisted.exporter as exporter
from flipkart_ai_assisted.exporter import (
    OFFICIAL_FILENAME,
    PARTIAL_FILENAME,
    RESULT_HEADERS,
    UNRESOLVED_FILENAME,
    ExportError,
    OutputValidationError,
    export_results,
)
from flipkart_ai_assisted.models import ErrorCode, InputDataset, InputRow, JobStatus
from flipkart_ai_assisted.state_store import StateStore


def _dataset(tmp_path: Path) -> InputDataset:
    return InputDataset(
        path=tmp_path / "input.xlsx",
        workbook_sha256="a" * 64,
        sheet_name="Sheet",
        headers=("FSN",),
        rows=(
            InputRow(2, " first ", "FIRST"),
            InputRow(3, "SECOND", "SECOND"),
            InputRow(4, "FiRsT", "FIRST"),
        ),
        unique_fsns=("FIRST", "SECOND"),
        duplicate_count=1,
        empty_count=0,
        invalid_count=0,
    )


def _rows(path: Path, sheet: str = "Results") -> list[tuple[object, ...]]:
    workbook = load_workbook(path, read_only=True, data_only=False)
    try:
        return list(workbook[sheet].iter_rows(values_only=True))
    finally:
        workbook.close()


def _transaction_artifacts(output: Path) -> list[Path]:
    return sorted(output.glob(".ai_assisted_export.*"))


def test_official_export_has_exact_contract_and_original_row_order(
    tmp_path: Path,
) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        store.complete_job("FIRST", JobStatus.YES)
        store.complete_job("SECOND", JobStatus.NO)

        artifacts = export_results(store, output_dir=output)

    assert artifacts.definitive is True
    assert artifacts.official_path == output.resolve() / OFFICIAL_FILENAME
    assert artifacts.partial_path is None
    values = _rows(artifacts.official_path)
    assert values == [
        RESULT_HEADERS,
        (" first ", "Yes"),
        ("SECOND", "No"),
        ("FiRsT", "Yes"),
    ]
    assert all(len(row) == 2 for row in values)


def test_unresolved_state_produces_partial_and_separate_report_only(
    tmp_path: Path,
) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        store.complete_job("FIRST", JobStatus.YES)
        artifacts = export_results(store, dataset, output_dir=output)

    assert artifacts.definitive is False
    assert artifacts.unresolved_count == 1
    assert not (output / OFFICIAL_FILENAME).exists()
    assert artifacts.partial_path == output.resolve() / PARTIAL_FILENAME
    assert artifacts.unresolved_path == output.resolve() / UNRESOLVED_FILENAME
    assert _rows(artifacts.partial_path) == [
        RESULT_HEADERS,
        (" first ", "Yes"),
        ("SECOND", None),
        ("FiRsT", "Yes"),
    ]
    unresolved = _rows(artifacts.unresolved_path, "Unresolved")
    assert unresolved[1][0:5] == ("SECOND", "SECOND", 3, "PENDING", 0)


def test_partial_export_retires_a_stale_official_workbook(tmp_path: Path) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    stale = output / OFFICIAL_FILENAME
    stale.write_bytes(b"stale official")
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        artifacts = export_results(store, output_dir=output)

    assert not stale.exists()
    assert artifacts.partial_path is not None and artifacts.partial_path.exists()
    assert artifacts.unresolved_path is not None and artifacts.unresolved_path.exists()
    assert not _transaction_artifacts(output)


def test_definitive_export_retires_stale_partial_artifacts(tmp_path: Path) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    (output / PARTIAL_FILENAME).write_bytes(b"stale partial")
    (output / UNRESOLVED_FILENAME).write_bytes(b"stale unresolved")
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        store.complete_job("FIRST", JobStatus.YES)
        store.complete_job("SECOND", JobStatus.NO)
        artifacts = export_results(store, output_dir=output)

    assert artifacts.official_path is not None and artifacts.official_path.exists()
    assert not (output / PARTIAL_FILENAME).exists()
    assert not (output / UNRESOLVED_FILENAME).exists()


def test_locked_stale_official_aborts_partial_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    stale = output / OFFICIAL_FILENAME
    stale.write_bytes(b"locked official")
    real_remove = exporter._remove_output

    def locked_opposite(path: Path) -> None:
        if path == stale.resolve():
            raise ExportError(f"Could not remove stale output {path}: simulated stale Excel lock")
        real_remove(path)

    monkeypatch.setattr(exporter, "_remove_output", locked_opposite)
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        with pytest.raises(ExportError, match="simulated stale Excel lock"):
            export_results(store, output_dir=output)

    assert stale.read_bytes() == b"locked official"
    assert not (output / PARTIAL_FILENAME).exists()
    assert not (output / UNRESOLVED_FILENAME).exists()
    assert not _transaction_artifacts(output)


def test_second_pair_publish_failure_restores_both_previous_workbooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        first = export_results(store, output_dir=output)
        assert first.partial_path is not None and first.unresolved_path is not None
        previous_partial = first.partial_path.read_bytes()
        previous_unresolved = first.unresolved_path.read_bytes()

        store.complete_job("FIRST", JobStatus.YES)
        store.claim_job("SECOND")
        store.fail_job(
            "SECOND",
            JobStatus.TERMINAL_ERROR,
            ErrorCode.IMAGE_DECODE_FAILED,
            "injected changed failure",
        )
        real_replace = exporter.os.replace

        def fail_results_publish(source: object, destination: object) -> None:
            source_path = Path(str(source))
            if Path(str(destination)) == first.partial_path and source_path.name.endswith(
                ".tmp.xlsx"
            ):
                raise PermissionError("simulated partial target lock")
            real_replace(source, destination)

        monkeypatch.setattr(exporter.os, "replace", fail_results_publish)
        with pytest.raises(ExportError, match="simulated partial target lock"):
            export_results(store, output_dir=output)

    assert first.partial_path.read_bytes() == previous_partial
    assert first.unresolved_path.read_bytes() == previous_unresolved
    assert not _transaction_artifacts(output)


def test_pair_publish_failure_without_previous_outputs_removes_new_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    real_replace = exporter.os.replace

    def fail_results_publish(source: object, destination: object) -> None:
        source_path = Path(str(source))
        destination_path = Path(str(destination))
        if destination_path == output.resolve() / PARTIAL_FILENAME and source_path.name.endswith(
            ".tmp.xlsx"
        ):
            raise PermissionError("simulated partial target lock")
        real_replace(source, destination)

    monkeypatch.setattr(exporter.os, "replace", fail_results_publish)
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        with pytest.raises(ExportError, match="simulated partial target lock"):
            export_results(store, output_dir=output)

    assert not (output / OFFICIAL_FILENAME).exists()
    assert not (output / PARTIAL_FILENAME).exists()
    assert not (output / UNRESOLVED_FILENAME).exists()
    assert not _transaction_artifacts(output)


def test_interrupted_publishing_restores_previous_outputs_on_recovery(
    tmp_path: Path,
) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        first = export_results(store, output_dir=output)

    assert first.partial_path is not None and first.unresolved_path is not None
    previous_partial = first.partial_path.read_bytes()
    previous_unresolved = first.unresolved_path.read_bytes()
    exporter._begin_output_transaction(output.resolve())

    # Starting publication never hides the previous-good public filenames.
    assert first.partial_path.read_bytes() == previous_partial
    assert first.unresolved_path.read_bytes() == previous_unresolved

    first.partial_path.write_bytes(b"interrupted replacement")
    first.unresolved_path.unlink()
    (output / OFFICIAL_FILENAME).write_bytes(b"incomplete official")

    exporter._recover_output_transaction(output.resolve())

    assert first.partial_path.read_bytes() == previous_partial
    assert first.unresolved_path.read_bytes() == previous_unresolved
    assert not (output / OFFICIAL_FILENAME).exists()
    assert not _transaction_artifacts(output)


def test_committed_transaction_keeps_new_outputs_during_recovery(tmp_path: Path) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        first = export_results(store, output_dir=output)

    assert first.partial_path is not None and first.unresolved_path is not None
    transaction = exporter._begin_output_transaction(output.resolve())
    new_official = b"committed official"
    (output / OFFICIAL_FILENAME).write_bytes(new_official)
    first.partial_path.unlink()
    first.unresolved_path.unlink()
    exporter._write_transaction_journal(transaction, "committed")

    exporter._recover_output_transaction(output.resolve())

    assert (output / OFFICIAL_FILENAME).read_bytes() == new_official
    assert not first.partial_path.exists()
    assert not first.unresolved_path.exists()
    assert not _transaction_artifacts(output)


def test_recovery_removes_pre_journal_orphan_artifacts_without_touching_outputs(
    tmp_path: Path,
) -> None:
    output = tmp_path / "output"
    output.mkdir()
    official = output / OFFICIAL_FILENAME
    official.write_bytes(b"previous good")
    (output / ".ai_assisted_export.abandoned.backup").write_bytes(b"orphan")
    (output / ".ai_assisted_export.abandoned.journal.tmp").write_bytes(b"orphan")

    exporter._recover_output_transaction(output.resolve())

    assert official.read_bytes() == b"previous good"
    assert not _transaction_artifacts(output)


def test_empty_invalid_input_is_retained_as_unresolved_not_no(tmp_path: Path) -> None:
    dataset = InputDataset(
        path=tmp_path / "input.xlsx",
        workbook_sha256="b" * 64,
        sheet_name="Sheet",
        headers=("FSN",),
        rows=(InputRow(2, "", None, ErrorCode.EMPTY_FSN),),
        unique_fsns=(),
        duplicate_count=0,
        empty_count=1,
        invalid_count=0,
    )
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        artifacts = export_results(store, output_dir=tmp_path / "output")

    assert artifacts.definitive is False
    assert _rows(artifacts.partial_path) == [RESULT_HEADERS, (None, None)]
    unresolved = _rows(artifacts.unresolved_path, "Unresolved")
    assert unresolved[1][3] == "INVALID_INPUT"
    assert unresolved[1][5] == "EMPTY_FSN"


def test_failed_validation_preserves_previous_good_workbook_and_cleans_temp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        store.complete_job("FIRST", JobStatus.YES)
        store.complete_job("SECOND", JobStatus.NO)
        good = export_results(store, output_dir=output).official_path
        assert good is not None
        before = good.read_bytes()

        def reject(*args: object, **kwargs: object) -> None:
            raise OutputValidationError("injected validation failure")

        monkeypatch.setattr(exporter, "validate_results_workbook", reject)
        with pytest.raises(OutputValidationError):
            export_results(store, output_dir=output)

    assert good.read_bytes() == before
    assert not list(output.glob("*.tmp.xlsx"))


def test_locked_destination_preserves_previous_good_workbook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        store.complete_job("FIRST", JobStatus.YES)
        store.complete_job("SECOND", JobStatus.NO)
        good = export_results(store, output_dir=output).official_path
        assert good is not None
        before = good.read_bytes()

        def locked(source: object, destination: object) -> None:
            raise PermissionError("simulated Excel lock")

        monkeypatch.setattr(exporter.os, "replace", locked)
        with pytest.raises(ExportError, match="simulated Excel lock"):
            export_results(store, output_dir=output)

    assert good.read_bytes() == before


def test_export_refuses_to_replace_the_bound_source_workbook(tmp_path: Path) -> None:
    output = tmp_path / "output"
    dataset = replace(_dataset(tmp_path), path=output / PARTIAL_FILENAME)
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        with pytest.raises(ExportError, match="immutable source"):
            export_results(store, output_dir=output)
