from __future__ import annotations

from pathlib import Path

import pytest
from openpyxl import Workbook

from flipkart_ai_assisted.input_loader import (
    FSNValidationError,
    InputWorkbookError,
    SourceWorkbookChangedError,
    assert_source_unchanged,
    file_sha256,
    load_input_workbook,
    normalize_fsn,
)
from flipkart_ai_assisted.models import ErrorCode


def _workbook(path: Path, header: str = "FSN", rows: tuple[object, ...] = ()) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.append([header])
    for value in rows:
        worksheet.append([value])
    workbook.save(path)
    workbook.close()


def test_load_normalizes_deduplicates_and_preserves_every_row(tmp_path: Path) -> None:
    path = tmp_path / "input.xlsx"
    _workbook(
        path,
        rows=(" abc123 ", "ABC123", None, 123, "bad-id", "z9abc"),
    )
    before = file_sha256(path)

    dataset = load_input_workbook(path)

    assert dataset.workbook_sha256 == before == file_sha256(path)
    assert dataset.unique_fsns == ("ABC123", "Z9ABC")
    assert dataset.duplicate_count == 1
    assert dataset.empty_count == 1
    assert dataset.invalid_count == 2
    assert [row.row_number for row in dataset.rows] == [2, 3, 4, 5, 6, 7]
    assert [row.original_fsn for row in dataset.rows] == [
        " abc123 ",
        "ABC123",
        "",
        "123",
        "bad-id",
        "z9abc",
    ]
    assert dataset.rows[2].validation_error == ErrorCode.EMPTY_FSN
    assert dataset.rows[3].validation_error == ErrorCode.INVALID_FSN


def test_header_is_required_but_whitespace_and_case_are_tolerated(tmp_path: Path) -> None:
    accepted = tmp_path / "accepted.xlsx"
    _workbook(accepted, header=" fsn ", rows=("ABCDE",))
    assert load_input_workbook(accepted).unique_fsns == ("ABCDE",)

    missing = tmp_path / "missing.xlsx"
    _workbook(missing, header="SKU", rows=("A1",))
    with pytest.raises(InputWorkbookError, match="Required column"):
        load_input_workbook(missing)


def test_non_string_and_punctuation_are_never_coerced_to_fsns() -> None:
    assert normalize_fsn(" ab123 ") == "AB123"
    with pytest.raises(FSNValidationError) as numeric:
        normalize_fsn(123)
    assert numeric.value.error_code == ErrorCode.INVALID_FSN
    with pytest.raises(FSNValidationError) as blank:
        normalize_fsn("   ")
    assert blank.value.error_code == ErrorCode.EMPTY_FSN
    with pytest.raises(FSNValidationError):
        normalize_fsn("ABC/123")
    with pytest.raises(FSNValidationError):
        normalize_fsn("A123")


def test_malformed_workbook_is_reported_without_library_exception(tmp_path: Path) -> None:
    path = tmp_path / "broken.xlsx"
    path.write_bytes(b"not a zip archive")
    with pytest.raises(InputWorkbookError, match="Unable to parse"):
        load_input_workbook(path)


def test_source_fingerprint_guard_detects_later_edit(tmp_path: Path) -> None:
    path = tmp_path / "input.xlsx"
    _workbook(path, rows=("ABC",))
    dataset = load_input_workbook(path)
    _workbook(path, rows=("DIFFERENT",))

    with pytest.raises(SourceWorkbookChangedError):
        assert_source_unchanged(dataset)
