"""Read and fingerprint FSN workbooks without ever modifying the source file.

The loader deliberately keeps two representations of every input row: the exact
cell text used for the output projection and a normalized identifier used for
deduplication and processing.  Invalid and empty rows are retained as unresolved
input, because silently dropping them would make a later ``No`` result unsafe.
"""

from __future__ import annotations

import re
from hashlib import sha256
from pathlib import Path
from typing import Final
from zipfile import BadZipFile, ZipFile

from openpyxl import load_workbook  # type: ignore[import-untyped]

from .models import ErrorCode, InputDataset, InputRow

_FSN_RE: Final[re.Pattern[str]] = re.compile(r"^[A-Z0-9]{5,64}$", re.ASCII)
_READ_CHUNK_SIZE: Final[int] = 1024 * 1024
_MAX_XLSX_BYTES: Final[int] = 50 * 1024 * 1024
_MAX_XLSX_ENTRIES: Final[int] = 4_096
_MAX_XLSX_UNCOMPRESSED_BYTES: Final[int] = 250 * 1024 * 1024
_MAX_XLSX_COMPRESSION_RATIO: Final[float] = 1_000.0


class InputWorkbookError(RuntimeError):
    """Raised when an input workbook cannot be read or has an unsafe layout."""


class FSNValidationError(ValueError):
    """A cell cannot be normalized to an FSN.

    ``error_code`` lets callers retain the distinction between an intentionally
    blank row and a syntactically invalid value.
    """

    def __init__(self, message: str, error_code: ErrorCode) -> None:
        super().__init__(message)
        self.error_code = error_code


class SourceWorkbookChangedError(InputWorkbookError):
    """The workbook bytes changed during or after the guarded read."""


def file_sha256(path: str | Path) -> str:
    """Return a streaming SHA-256 digest without changing file metadata."""

    source = Path(path)
    digest = sha256()
    try:
        with source.open("rb") as handle:
            while chunk := handle.read(_READ_CHUNK_SIZE):
                digest.update(chunk)
    except OSError as exc:
        raise InputWorkbookError(f"Unable to read input workbook {source}: {exc}") from exc
    return digest.hexdigest()


def normalize_fsn(value: object) -> str:
    """Normalize an Excel cell to the canonical processing identifier.

    Flipkart identifiers observed by this application are ASCII alphanumeric.
    The loader intentionally does not coerce numbers, booleans, dates, or formula
    results to strings: Excel may already have destroyed leading zeroes in those
    types, so treating the coercion as an identifier could scan the wrong product.
    """

    if value is None or (isinstance(value, str) and not value.strip()):
        raise FSNValidationError("FSN cell is empty", ErrorCode.EMPTY_FSN)
    if not isinstance(value, str):
        raise FSNValidationError(
            f"FSN must be stored as text, not {type(value).__name__}",
            ErrorCode.INVALID_FSN,
        )

    normalized = value.strip().upper()
    if not _FSN_RE.fullmatch(normalized):
        raise FSNValidationError(
            "FSN must contain only 5-64 ASCII letters or digits",
            ErrorCode.INVALID_FSN,
        )
    return normalized


def _original_cell_text(value: object) -> str:
    """Create the non-lossy-enough display form retained in :class:`InputRow`."""

    if value is None:
        return ""
    return value if isinstance(value, str) else str(value)


def _validate_xlsx_archive(source: Path) -> None:
    if source.stat().st_size > _MAX_XLSX_BYTES:
        raise InputWorkbookError("Input workbook exceeds the compressed size limit")
    try:
        with ZipFile(source) as archive:
            entries = archive.infolist()
    except (OSError, BadZipFile) as exc:
        raise InputWorkbookError(f"Unable to parse workbook archive: {exc}") from exc
    if len(entries) > _MAX_XLSX_ENTRIES:
        raise InputWorkbookError("Input workbook has too many ZIP entries")
    total_uncompressed = 0
    for entry in entries:
        parts = Path(entry.filename.replace("\\", "/")).parts
        if entry.flag_bits & 0x1 or entry.filename.startswith(("/", "\\")) or ".." in parts:
            raise InputWorkbookError("Input workbook contains an unsafe ZIP entry")
        total_uncompressed += entry.file_size
        if total_uncompressed > _MAX_XLSX_UNCOMPRESSED_BYTES:
            raise InputWorkbookError("Input workbook exceeds the uncompressed size limit")
        if entry.file_size and entry.compress_size == 0:
            raise InputWorkbookError("Input workbook contains an invalid compressed entry")
        if (
            entry.compress_size
            and entry.file_size / entry.compress_size > _MAX_XLSX_COMPRESSION_RATIO
        ):
            raise InputWorkbookError("Input workbook contains a pathological compression ratio")


def load_input_workbook(
    path: str | Path,
    *,
    sheet_name: str | None = None,
    fsn_header: str = "FSN",
) -> InputDataset:
    """Load one worksheet, preserving row order and deduplicating normalized FSNs.

    The file is opened read-only and hashed both before and after parsing.  A
    concurrent edit therefore fails explicitly instead of binding checkpoint
    state to a workbook that was only partly observed.
    """

    source = Path(path).expanduser().resolve()
    if not source.exists():
        raise InputWorkbookError(f"Input workbook does not exist: {source}")
    if not source.is_file():
        raise InputWorkbookError(f"Input workbook is not a regular file: {source}")
    if source.suffix.casefold() != ".xlsx":
        raise InputWorkbookError(f"Input workbook must be an .xlsx file: {source}")
    _validate_xlsx_archive(source)

    digest_before = file_sha256(source)
    workbook = None
    try:
        # keep_links=False avoids resolving or preserving untrusted external links.
        # data_only=False makes formula cells visibly invalid instead of accepting
        # a cached value whose origin cannot be audited.
        workbook = load_workbook(
            source,
            read_only=True,
            data_only=False,
            keep_links=False,
        )
        if not workbook.sheetnames:
            raise InputWorkbookError("Input workbook has no worksheets")
        selected_sheet = sheet_name or workbook.sheetnames[0]
        if selected_sheet not in workbook.sheetnames:
            raise InputWorkbookError(
                f"Worksheet {selected_sheet!r} was not found; available: "
                f"{', '.join(workbook.sheetnames)}"
            )
        worksheet = workbook[selected_sheet]

        header_values = next(
            worksheet.iter_rows(min_row=1, max_row=1, values_only=True),
            (),
        )
        headers = tuple(_original_cell_text(value) for value in header_values)
        expected = fsn_header.strip().casefold()
        matches = [
            index
            for index, value in enumerate(header_values)
            if isinstance(value, str) and value.strip().casefold() == expected
        ]
        if not matches:
            raise InputWorkbookError(
                f"Required column {fsn_header!r} is missing from worksheet {selected_sheet!r}"
            )
        if len(matches) != 1:
            raise InputWorkbookError(
                f"Worksheet {selected_sheet!r} contains more than one {fsn_header!r} column"
            )
        fsn_column = matches[0] + 1

        rows: list[InputRow] = []
        unique_fsns: list[str] = []
        seen: set[str] = set()
        duplicate_count = 0
        empty_count = 0
        invalid_count = 0

        # Reading just the FSN column prevents unrelated formulae or bulky cell
        # contents from entering the processing boundary.
        for values in worksheet.iter_rows(
            min_row=2,
            min_col=fsn_column,
            max_col=fsn_column,
            values_only=True,
        ):
            value = values[0] if values else None
            original = _original_cell_text(value)
            normalized: str | None
            validation_error: ErrorCode | None
            try:
                normalized = normalize_fsn(value)
                validation_error = None
            except FSNValidationError as exc:
                normalized = None
                validation_error = exc.error_code
                if exc.error_code == ErrorCode.EMPTY_FSN:
                    empty_count += 1
                else:
                    invalid_count += 1

            row_number = len(rows) + 2
            rows.append(
                InputRow(
                    row_number=row_number,
                    original_fsn=original,
                    normalized_fsn=normalized,
                    validation_error=validation_error,
                )
            )
            if normalized is not None:
                if normalized in seen:
                    duplicate_count += 1
                else:
                    seen.add(normalized)
                    unique_fsns.append(normalized)
    except InputWorkbookError:
        raise
    except (OSError, ValueError, KeyError, BadZipFile, EOFError) as exc:
        # openpyxl reports corrupt ZIP/XML workbooks through several exception
        # classes.  Do not leak library-specific failures through the CLI layer.
        raise InputWorkbookError(f"Unable to parse input workbook {source}: {exc}") from exc
    finally:
        if workbook is not None:
            workbook.close()

    digest_after = file_sha256(source)
    if digest_after != digest_before:
        raise SourceWorkbookChangedError(
            f"Input workbook changed while it was being read: {source}"
        )

    return InputDataset(
        path=source,
        workbook_sha256=digest_before,
        sheet_name=selected_sheet,
        headers=headers,
        rows=tuple(rows),
        unique_fsns=tuple(unique_fsns),
        duplicate_count=duplicate_count,
        empty_count=empty_count,
        invalid_count=invalid_count,
    )


def assert_source_unchanged(dataset: InputDataset) -> None:
    """Refuse continuation if the workbook no longer matches its input digest."""

    current = file_sha256(dataset.path)
    if current != dataset.workbook_sha256:
        raise SourceWorkbookChangedError(f"Input workbook fingerprint changed: {dataset.path}")


# A concise alias is useful to CLI and integration callers while the explicit
# name remains clearer in documentation.
load_input = load_input_workbook


__all__ = [
    "FSNValidationError",
    "InputWorkbookError",
    "SourceWorkbookChangedError",
    "assert_source_unchanged",
    "file_sha256",
    "load_input",
    "load_input_workbook",
    "normalize_fsn",
]
