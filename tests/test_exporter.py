from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from openpyxl import Workbook, load_workbook

import flipkart_ai_assisted.exporter as exporter
from flipkart_ai_assisted.exporter import (
    NEWLY_DETECTED_FILENAME,
    NO_LONGER_DETECTED_FILENAME,
    OFFICIAL_FILENAME,
    PARTIAL_FILENAME,
    RESULT_HEADERS,
    UNRESOLVED_FILENAME,
    YES_ONLY_FILENAME,
    ExportError,
    OutputValidationError,
    export_daily_results,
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


def test_unresolved_state_produces_cant_confirm_and_separate_diagnostics(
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
    assert artifacts.official_path == output.resolve() / OFFICIAL_FILENAME
    assert artifacts.partial_path is None
    assert artifacts.unresolved_path == output.resolve() / UNRESOLVED_FILENAME
    assert _rows(artifacts.official_path) == [
        RESULT_HEADERS,
        (" first ", "Yes"),
        ("SECOND", "Can't Confirm"),
        ("FiRsT", "Yes"),
    ]
    assert _rows(artifacts.yes_only_path) == [
        RESULT_HEADERS,
        (" first ", "Yes"),
        ("FiRsT", "Yes"),
    ]
    unresolved = _rows(artifacts.unresolved_path, "Unresolved")
    assert unresolved[1][0:5] == ("SECOND", "SECOND", 3, "PENDING", 0)


def test_three_value_export_replaces_a_stale_official_workbook(tmp_path: Path) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    stale = output / OFFICIAL_FILENAME
    stale.write_bytes(b"stale official")
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        artifacts = export_results(store, output_dir=output)

    assert stale.exists()
    assert stale.read_bytes() != b"stale official"
    assert artifacts.official_path.exists()
    assert artifacts.yes_only_path.exists()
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


def test_locked_official_aborts_three_value_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    output.mkdir()
    stale = output / OFFICIAL_FILENAME
    stale.write_bytes(b"locked official")
    real_replace = exporter.os.replace

    def locked_opposite(source: object, destination: object) -> None:
        source_path = Path(str(source))
        if Path(str(destination)) == stale.resolve() and source_path.name.endswith(".tmp.xlsx"):
            raise PermissionError("simulated stale Excel lock")
        real_replace(source, destination)

    monkeypatch.setattr(exporter.os, "replace", locked_opposite)
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        with pytest.raises(ExportError, match="simulated stale Excel lock"):
            export_results(store, output_dir=output)

    assert stale.read_bytes() == b"locked official"
    assert not (output / YES_ONLY_FILENAME).exists()
    assert not (output / UNRESOLVED_FILENAME).exists()
    assert not _transaction_artifacts(output)


def test_bundle_publish_failure_restores_all_previous_workbooks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        first = export_results(store, output_dir=output)
        assert first.unresolved_path is not None
        previous_official = first.official_path.read_bytes()
        previous_yes = first.yes_only_path.read_bytes()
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
            if Path(str(destination)) == first.official_path and source_path.name.endswith(
                ".tmp.xlsx"
            ):
                raise PermissionError("simulated official target lock")
            real_replace(source, destination)

        monkeypatch.setattr(exporter.os, "replace", fail_results_publish)
        with pytest.raises(ExportError, match="simulated official target lock"):
            export_results(store, output_dir=output)

    assert first.official_path.read_bytes() == previous_official
    assert first.yes_only_path.read_bytes() == previous_yes
    assert first.unresolved_path.read_bytes() == previous_unresolved
    assert not _transaction_artifacts(output)


def test_bundle_publish_failure_without_previous_outputs_removes_new_members(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    real_replace = exporter.os.replace

    def fail_results_publish(source: object, destination: object) -> None:
        source_path = Path(str(source))
        destination_path = Path(str(destination))
        if destination_path == output.resolve() / OFFICIAL_FILENAME and source_path.name.endswith(
            ".tmp.xlsx"
        ):
            raise PermissionError("simulated official target lock")
        real_replace(source, destination)

    monkeypatch.setattr(exporter.os, "replace", fail_results_publish)
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        with pytest.raises(ExportError, match="simulated official target lock"):
            export_results(store, output_dir=output)

    assert not (output / OFFICIAL_FILENAME).exists()
    assert not (output / YES_ONLY_FILENAME).exists()
    assert not (output / NEWLY_DETECTED_FILENAME).exists()
    assert not (output / NO_LONGER_DETECTED_FILENAME).exists()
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

    assert first.unresolved_path is not None
    previous_official = first.official_path.read_bytes()
    previous_yes = first.yes_only_path.read_bytes()
    previous_unresolved = first.unresolved_path.read_bytes()
    exporter._begin_output_transaction(output.resolve())

    # Starting publication never hides the previous-good public filenames.
    assert first.official_path.read_bytes() == previous_official
    assert first.yes_only_path.read_bytes() == previous_yes
    assert first.unresolved_path.read_bytes() == previous_unresolved

    first.official_path.write_bytes(b"interrupted replacement")
    first.yes_only_path.unlink()
    first.unresolved_path.unlink()
    (output / PARTIAL_FILENAME).write_bytes(b"obsolete partial")

    exporter._recover_output_transaction(output.resolve())

    assert first.official_path.read_bytes() == previous_official
    assert first.yes_only_path.read_bytes() == previous_yes
    assert first.unresolved_path.read_bytes() == previous_unresolved
    assert not (output / PARTIAL_FILENAME).exists()
    assert not _transaction_artifacts(output)


def test_committed_transaction_keeps_new_outputs_during_recovery(tmp_path: Path) -> None:
    dataset = _dataset(tmp_path)
    output = tmp_path / "output"
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        first = export_results(store, output_dir=output)

    assert first.unresolved_path is not None
    transaction = exporter._begin_output_transaction(output.resolve())
    new_official = b"committed official"
    (output / OFFICIAL_FILENAME).write_bytes(new_official)
    first.yes_only_path.write_bytes(b"committed yes")
    first.unresolved_path.unlink()
    exporter._write_transaction_journal(transaction, "committed")

    exporter._recover_output_transaction(output.resolve())

    assert (output / OFFICIAL_FILENAME).read_bytes() == new_official
    assert first.yes_only_path.read_bytes() == b"committed yes"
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
    assert _rows(artifacts.official_path) == [RESULT_HEADERS, (None, "Can't Confirm")]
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


def test_results_validator_rejects_formula_cells_even_when_text_matches(
    tmp_path: Path,
) -> None:
    path = tmp_path / "formula.xlsx"
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "Results"
    worksheet.append(RESULT_HEADERS)
    worksheet.append(["=2+2", "No"])
    workbook.save(path)
    workbook.close()

    with pytest.raises(OutputValidationError, match="Formula cells are forbidden"):
        exporter.validate_results_workbook(path, [("=2+2", "No")], definitive=True)


def test_daily_export_writes_dated_and_latest_three_value_contract(tmp_path: Path) -> None:
    dataset = _dataset(tmp_path)
    root = tmp_path / "output"
    timestamp = "20260715T120000+0530"
    with StateStore(tmp_path / "day-one.db") as store:
        store.bind_input(dataset)
        store.complete_job("FIRST", JobStatus.YES)
        artifacts = export_daily_results(
            store,
            dataset,
            output_root=root,
            run_timestamp=timestamp,
        )

    assert artifacts.run_directory == root.resolve() / "runs" / timestamp
    assert artifacts.latest_directory == root.resolve() / "latest"
    assert artifacts.comparison_available is False
    for directory in (artifacts.run_directory, artifacts.latest_directory):
        assert directory is not None
        assert _rows(directory / OFFICIAL_FILENAME) == [
            RESULT_HEADERS,
            (" first ", "Yes"),
            ("SECOND", "Can't Confirm"),
            ("FiRsT", "Yes"),
        ]
        assert _rows(directory / YES_ONLY_FILENAME) == [
            RESULT_HEADERS,
            (" first ", "Yes"),
            ("FiRsT", "Yes"),
        ]
        assert _rows(directory / NEWLY_DETECTED_FILENAME) == [RESULT_HEADERS]
        assert _rows(directory / NO_LONGER_DETECTED_FILENAME) == [RESULT_HEADERS]


def test_daily_manifest_failure_rolls_back_the_whole_dated_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dataset = _dataset(tmp_path)
    root = tmp_path / "output"
    timestamp = "20260715T120000+0530"
    run_dir = root.resolve() / "runs" / timestamp
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.bind_input(dataset)
        export_daily_results(store, dataset, output_root=root, run_timestamp=timestamp)
        previous = {
            name: (run_dir / name).read_bytes()
            for name in (*exporter._OUTPUT_FILENAMES, exporter.RUN_MANIFEST_FILENAME)
            if (run_dir / name).exists()
        }
        store.complete_job("FIRST", JobStatus.YES)
        real_replace = exporter.os.replace

        def reject_manifest(source: object, destination: object) -> None:
            if Path(str(destination)) == run_dir / exporter.RUN_MANIFEST_FILENAME:
                raise PermissionError("simulated manifest lock")
            real_replace(source, destination)

        monkeypatch.setattr(exporter.os, "replace", reject_manifest)
        with pytest.raises(ExportError, match="simulated manifest lock"):
            export_daily_results(store, dataset, output_root=root, run_timestamp=timestamp)

    assert {name: (run_dir / name).read_bytes() for name in previous} == previous
    assert not _transaction_artifacts(run_dir)


def test_daily_comparison_uses_previous_successful_snapshot(tmp_path: Path) -> None:
    dataset = _dataset(tmp_path)
    root = tmp_path / "output"
    with StateStore(tmp_path / "day-one.db") as first_store:
        first_store.bind_input(dataset)
        first_store.complete_job("FIRST", JobStatus.YES)
        first_store.complete_job("SECOND", JobStatus.NO)
        export_daily_results(
            first_store,
            dataset,
            output_root=root,
            run_timestamp="20260714T120000+0530",
        )

    with StateStore(tmp_path / "day-two.db") as second_store:
        second_store.bind_input(dataset)
        second_store.complete_job("FIRST", JobStatus.NO)
        second_store.complete_job("SECOND", JobStatus.YES)
        artifacts = export_daily_results(
            second_store,
            dataset,
            output_root=root,
            run_timestamp="20260715T120000+0530",
        )

    assert artifacts.comparison_available is True
    assert _rows(artifacts.newly_detected_path) == [RESULT_HEADERS, ("SECOND", "Yes")]
    assert _rows(artifacts.no_longer_detected_path) == [RESULT_HEADERS, (" first ", "No")]
    latest = root.resolve() / "latest"
    assert _rows(latest / OFFICIAL_FILENAME) == _rows(artifacts.official_path)


def test_retrying_older_daily_run_never_compares_against_a_future_run(tmp_path: Path) -> None:
    dataset = _dataset(tmp_path)
    root = tmp_path / "output"
    with StateStore(tmp_path / "day-14.db") as store:
        store.bind_input(dataset)
        store.complete_job("FIRST", JobStatus.YES)
        store.complete_job("SECOND", JobStatus.NO)
        export_daily_results(
            store,
            dataset,
            output_root=root,
            run_timestamp="20260714T120000+0530",
        )
    with StateStore(tmp_path / "day-16.db") as store:
        store.bind_input(dataset)
        store.complete_job("FIRST", JobStatus.NO)
        store.complete_job("SECOND", JobStatus.YES)
        export_daily_results(
            store,
            dataset,
            output_root=root,
            run_timestamp="20260716T120000+0530",
        )
    latest = root.resolve() / "latest"
    latest_before = {
        name: (latest / name).read_bytes()
        for name in (*exporter._OUTPUT_FILENAMES, exporter.RUN_MANIFEST_FILENAME)
        if (latest / name).exists()
    }
    with StateStore(tmp_path / "day-15.db") as store:
        store.bind_input(dataset)
        store.complete_job("FIRST", JobStatus.NO)
        store.complete_job("SECOND", JobStatus.YES)
        artifacts = export_daily_results(
            store,
            dataset,
            output_root=root,
            run_timestamp="20260715T120000+0530",
        )

    assert artifacts.comparison_available is True
    assert artifacts.latest_directory is None
    assert _rows(artifacts.newly_detected_path) == [RESULT_HEADERS, ("SECOND", "Yes")]
    assert _rows(artifacts.no_longer_detected_path) == [RESULT_HEADERS, (" first ", "No")]
    assert {name: (latest / name).read_bytes() for name in latest_before} == latest_before
