"""Validated atomic Excel projections of the canonical SQLite state.

The official workbook is emitted only when every source row resolves through a
normalized FSN to a definitive ``YES`` or ``NO`` job.  Otherwise a separately
named partial workbook and an unresolved report are produced; missing results are
left blank and can never be mistaken for ``No``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Final
from uuid import uuid4

from openpyxl import Workbook, load_workbook  # type: ignore[import-untyped]

from .models import InputDataset
from .state_store import DEFINITIVE_STATUSES, JobRecord, StateStore

RESULTS_SHEET: Final[str] = "Results"
RESULT_HEADERS: Final[tuple[str, str]] = (
    "FSN",
    "AI Assisted Image Present?",
)
OFFICIAL_FILENAME: Final[str] = "ai_assisted_results.xlsx"
PARTIAL_FILENAME: Final[str] = "ai_assisted_results_partial.xlsx"
UNRESOLVED_FILENAME: Final[str] = "unresolved_fsn.xlsx"
UNRESOLVED_SHEET: Final[str] = "Unresolved"
UNRESOLVED_HEADERS: Final[tuple[str, ...]] = (
    "FSN",
    "Normalized FSN",
    "Input Row",
    "Status",
    "Attempts",
    "Error Code",
    "Error Message",
)
_ILLEGAL_EXCEL_CHARACTERS: Final[re.Pattern[str]] = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")
_TRANSACTION_VERSION: Final[int] = 1
_TRANSACTION_PREFIX: Final[str] = ".ai_assisted_export."
_TRANSACTION_JOURNAL: Final[str] = f"{_TRANSACTION_PREFIX}transaction.json"
_TRANSACTION_BACKUP_SUFFIX: Final[str] = ".backup"
_TRANSACTION_TEMP_SUFFIX: Final[str] = ".journal.tmp"
_COPY_CHUNK_BYTES: Final[int] = 1024 * 1024
_OUTPUT_FILENAMES: Final[tuple[str, str, str]] = (
    OFFICIAL_FILENAME,
    PARTIAL_FILENAME,
    UNRESOLVED_FILENAME,
)


class ExportError(RuntimeError):
    """An export failed without changing the last known-good destination."""


class OutputValidationError(ExportError):
    """A newly written workbook did not meet its projection contract."""


@dataclass(frozen=True, slots=True)
class _TransactionEntry:
    name: str
    existed: bool
    backup_name: str | None
    sha256: str | None


@dataclass(frozen=True, slots=True)
class _OutputTransaction:
    directory: Path
    transaction_id: str
    entries: tuple[_TransactionEntry, ...]

    @property
    def journal_path(self) -> Path:
        return self.directory / _TRANSACTION_JOURNAL


def _transaction_backup_name(transaction_id: str, output_name: str) -> str:
    return f"{_TRANSACTION_PREFIX}{transaction_id}.{output_name}{_TRANSACTION_BACKUP_SUFFIX}"


def _transaction_temp_path(transaction: _OutputTransaction) -> Path:
    return transaction.directory / (
        f"{_TRANSACTION_PREFIX}{transaction.transaction_id}{_TRANSACTION_TEMP_SUFFIX}"
    )


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_COPY_CHUNK_BYTES):
            digest.update(chunk)
    return digest.hexdigest()


def _copy_durable_backup(source: Path, destination: Path) -> str:
    """Copy a previous output without making it disappear from its public name."""

    digest = hashlib.sha256()
    try:
        with source.open("rb") as source_handle, destination.open("xb") as backup_handle:
            while chunk := source_handle.read(_COPY_CHUNK_BYTES):
                backup_handle.write(chunk)
                digest.update(chunk)
            backup_handle.flush()
            os.fsync(backup_handle.fileno())
    except OSError as exc:
        with suppress(OSError):
            destination.unlink(missing_ok=True)
        raise ExportError(f"Could not back up existing output {source}: {exc}") from exc
    return digest.hexdigest()


def _transaction_payload(transaction: _OutputTransaction, phase: str) -> dict[str, Any]:
    return {
        "version": _TRANSACTION_VERSION,
        "transaction_id": transaction.transaction_id,
        "phase": phase,
        "entries": [
            {
                "name": entry.name,
                "existed": entry.existed,
                "backup_name": entry.backup_name,
                "sha256": entry.sha256,
            }
            for entry in transaction.entries
        ],
    }


def _write_transaction_journal(transaction: _OutputTransaction, phase: str) -> None:
    if phase not in {"publishing", "committed"}:
        raise ValueError(f"Invalid export transaction phase: {phase}")
    temporary = _transaction_temp_path(transaction)
    encoded = (
        json.dumps(
            _transaction_payload(transaction, phase),
            ensure_ascii=True,
            separators=(",", ":"),
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    try:
        with temporary.open("xb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, transaction.journal_path)
    except OSError as exc:
        with suppress(OSError):
            temporary.unlink(missing_ok=True)
        raise ExportError(f"Could not persist Excel export transaction journal: {exc}") from exc


def _parse_transaction(directory: Path, payload: object) -> tuple[_OutputTransaction, str]:
    if not isinstance(payload, dict):
        raise ExportError("Excel export transaction journal root is invalid")
    if payload.get("version") != _TRANSACTION_VERSION:
        raise ExportError("Excel export transaction journal version is unsupported")
    transaction_id = payload.get("transaction_id")
    phase = payload.get("phase")
    raw_entries = payload.get("entries")
    if not isinstance(transaction_id, str) or re.fullmatch(r"[0-9a-f]{32}", transaction_id) is None:
        raise ExportError("Excel export transaction identifier is invalid")
    if phase not in {"publishing", "committed"}:
        raise ExportError("Excel export transaction phase is invalid")
    if not isinstance(raw_entries, list):
        raise ExportError("Excel export transaction entries are invalid")

    entries: list[_TransactionEntry] = []
    seen: set[str] = set()
    for raw_entry in raw_entries:
        if not isinstance(raw_entry, dict):
            raise ExportError("Excel export transaction entry is invalid")
        name = raw_entry.get("name")
        existed = raw_entry.get("existed")
        backup_name = raw_entry.get("backup_name")
        sha256 = raw_entry.get("sha256")
        if name not in _OUTPUT_FILENAMES or name in seen:
            raise ExportError("Excel export transaction output name is invalid")
        if not isinstance(existed, bool):
            raise ExportError("Excel export transaction existence flag is invalid")
        expected_backup = _transaction_backup_name(transaction_id, name)
        if existed:
            if backup_name != expected_backup:
                raise ExportError("Excel export transaction backup name is invalid")
            if not isinstance(sha256, str) or re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
                raise ExportError("Excel export transaction backup hash is invalid")
        elif backup_name is not None or sha256 is not None:
            raise ExportError("Excel export transaction has a backup for a missing output")
        seen.add(name)
        entries.append(_TransactionEntry(name, existed, backup_name, sha256))
    if seen != set(_OUTPUT_FILENAMES):
        raise ExportError("Excel export transaction does not cover every output filename")
    entries.sort(key=lambda item: _OUTPUT_FILENAMES.index(item.name))
    return _OutputTransaction(directory, transaction_id, tuple(entries)), str(phase)


def _read_transaction_journal(directory: Path) -> tuple[_OutputTransaction, str]:
    journal = directory / _TRANSACTION_JOURNAL
    try:
        payload = json.loads(journal.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ExportError(f"Could not read Excel export transaction journal: {exc}") from exc
    return _parse_transaction(directory, payload)


def _transaction_artifact_paths(directory: Path) -> tuple[Path, ...]:
    if not directory.exists():
        return ()
    return tuple(
        path
        for path in directory.glob(f"{_TRANSACTION_PREFIX}*")
        if path.name != _TRANSACTION_JOURNAL
        and path.name.endswith((_TRANSACTION_BACKUP_SUFFIX, _TRANSACTION_TEMP_SUFFIX))
    )


def _cleanup_orphan_transaction_artifacts(directory: Path) -> None:
    errors: list[str] = []
    for path in _transaction_artifact_paths(directory):
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            errors.append(f"{path.name}: {exc}")
    if errors:
        raise ExportError(
            "Could not remove orphan Excel export transaction artifacts: " + "; ".join(errors)
        )


def _rollback_output_transaction(transaction: _OutputTransaction) -> None:
    """Idempotently restore the exact pre-publication output set."""

    errors: list[str] = []
    for entry in transaction.entries:
        output = transaction.directory / entry.name
        backup = None if entry.backup_name is None else transaction.directory / entry.backup_name
        try:
            if entry.existed:
                if entry.sha256 is None or backup is None:
                    raise ExportError(f"Missing rollback metadata for {entry.name}")
                current_matches = output.exists() and _file_sha256(output) == entry.sha256
                if current_matches:
                    backup.unlink(missing_ok=True)
                elif backup.exists():
                    os.replace(backup, output)
                    if _file_sha256(output) != entry.sha256:
                        raise ExportError(f"Restored backup hash is invalid for {entry.name}")
                else:
                    raise ExportError(f"Previous-good backup is missing for {entry.name}")
            else:
                output.unlink(missing_ok=True)
        except (OSError, ExportError) as exc:
            errors.append(f"{entry.name}: {exc}")
    if errors:
        raise ExportError(
            "Excel export rollback is incomplete; transaction artifacts were retained: "
            + "; ".join(errors)
        )
    try:
        transaction.journal_path.unlink(missing_ok=True)
        _cleanup_orphan_transaction_artifacts(transaction.directory)
    except OSError as exc:
        raise ExportError(f"Could not finalize Excel export rollback: {exc}") from exc


def _cleanup_committed_transaction(transaction: _OutputTransaction) -> None:
    errors: list[str] = []
    for entry in transaction.entries:
        if entry.backup_name is None:
            continue
        backup = transaction.directory / entry.backup_name
        try:
            backup.unlink(missing_ok=True)
        except OSError as exc:
            errors.append(f"{backup.name}: {exc}")
    if errors:
        raise ExportError(
            "Excel export committed, but backup cleanup is incomplete: " + "; ".join(errors)
        )
    try:
        transaction.journal_path.unlink(missing_ok=True)
        _cleanup_orphan_transaction_artifacts(transaction.directory)
    except OSError as exc:
        raise ExportError(f"Excel export committed, but journal cleanup failed: {exc}") from exc


def _recover_output_transaction(directory: Path) -> None:
    """Recover a journal left by abrupt termination before starting a new export."""

    journal = directory / _TRANSACTION_JOURNAL
    if not journal.exists():
        _cleanup_orphan_transaction_artifacts(directory)
        return
    transaction, phase = _read_transaction_journal(directory)
    if phase == "publishing":
        _rollback_output_transaction(transaction)
    else:
        _cleanup_committed_transaction(transaction)


def _begin_output_transaction(directory: Path) -> _OutputTransaction:
    directory.mkdir(parents=True, exist_ok=True)
    _recover_output_transaction(directory)
    transaction_id = uuid4().hex
    entries: list[_TransactionEntry] = []
    try:
        for name in _OUTPUT_FILENAMES:
            output = directory / name
            if output.exists():
                backup_name = _transaction_backup_name(transaction_id, name)
                sha256 = _copy_durable_backup(output, directory / backup_name)
                entries.append(_TransactionEntry(name, True, backup_name, sha256))
            else:
                entries.append(_TransactionEntry(name, False, None, None))
        transaction = _OutputTransaction(directory, transaction_id, tuple(entries))
        _write_transaction_journal(transaction, "publishing")
    except BaseException:
        for entry in entries:
            if entry.backup_name is not None:
                with suppress(OSError):
                    (directory / entry.backup_name).unlink(missing_ok=True)
        with suppress(OSError):
            (directory / f"{_TRANSACTION_PREFIX}{transaction_id}{_TRANSACTION_TEMP_SUFFIX}").unlink(
                missing_ok=True
            )
        raise
    return transaction


@contextmanager
def _output_transaction(directory: Path) -> Iterator[None]:
    transaction = _begin_output_transaction(directory)
    try:
        yield
    except BaseException as original_error:
        try:
            _rollback_output_transaction(transaction)
        except ExportError as rollback_error:
            raise ExportError(
                f"Excel export failed and rollback requires recovery: {rollback_error}"
            ) from original_error
        raise
    else:
        try:
            _write_transaction_journal(transaction, "committed")
        except ExportError as commit_error:
            try:
                _rollback_output_transaction(transaction)
            except ExportError as rollback_error:
                raise ExportError(
                    "Excel export could not commit and rollback requires recovery: "
                    f"{rollback_error}"
                ) from commit_error
            raise
        _cleanup_committed_transaction(transaction)


def _remove_output(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError as exc:
        raise ExportError(f"Could not remove stale output {path}: {exc}") from exc


@dataclass(frozen=True, slots=True)
class ExportArtifacts:
    """Paths written by one export operation."""

    definitive: bool
    row_count: int
    unresolved_count: int
    official_path: Path | None = None
    partial_path: Path | None = None
    unresolved_path: Path | None = None

    @property
    def results_path(self) -> Path:
        path = self.official_path or self.partial_path
        if path is None:  # pragma: no cover - protected by exporter construction
            raise ExportError("No results workbook was produced")
        return path


@dataclass(frozen=True, slots=True)
class _UnresolvedRow:
    original_fsn: str
    normalized_fsn: str | None
    input_row: int
    status: str
    attempts: int
    error_code: str | None
    error_message: str | None


def _safe_excel_text(value: object) -> str:
    """Store untrusted text literally and within Excel's cell-size boundary."""

    text = _ILLEGAL_EXCEL_CHARACTERS.sub("", "" if value is None else str(value))
    return text[:32767]


def _set_literal_cell(worksheet: Any, row: int, column: int, value: object) -> None:
    # Assigning a leading '=' normally creates a formula in openpyxl. Marking the
    # data type explicitly protects operators opening unresolved untrusted input.
    cell = worksheet.cell(row=row, column=column, value=_safe_excel_text(value))
    cell.data_type = "s"


def _write_results_workbook(
    path: Path,
    rows: Sequence[tuple[str, str | None]],
) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = RESULTS_SHEET
    for column, header in enumerate(RESULT_HEADERS, start=1):
        _set_literal_cell(worksheet, 1, column, header)
    for output_row, (fsn, result) in enumerate(rows, start=2):
        _set_literal_cell(worksheet, output_row, 1, fsn)
        if result is not None:
            _set_literal_cell(worksheet, output_row, 2, result)
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = f"A1:B{max(1, len(rows) + 1)}"
    workbook.save(path)
    workbook.close()


def _write_unresolved_workbook(
    path: Path,
    rows: Sequence[_UnresolvedRow],
) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = UNRESOLVED_SHEET
    for column, header in enumerate(UNRESOLVED_HEADERS, start=1):
        _set_literal_cell(worksheet, 1, column, header)
    for output_row, item in enumerate(rows, start=2):
        values: tuple[object, ...] = (
            item.original_fsn,
            item.normalized_fsn or "",
            item.input_row,
            item.status,
            item.attempts,
            item.error_code or "",
            item.error_message or "",
        )
        for column, value in enumerate(values, start=1):
            if column in (3, 5):
                worksheet.cell(row=output_row, column=column, value=value)
            else:
                _set_literal_cell(worksheet, output_row, column, value)
    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = f"A1:G{max(1, len(rows) + 1)}"
    workbook.save(path)
    workbook.close()


def validate_results_workbook(
    path: str | Path,
    expected_rows: Sequence[tuple[str, str | None]],
    *,
    definitive: bool,
) -> None:
    """Reopen and verify headers, row count, values, and original order."""

    workbook_path = Path(path)
    workbook = None
    try:
        workbook = load_workbook(
            workbook_path,
            read_only=True,
            data_only=False,
            keep_links=False,
        )
        if workbook.sheetnames != [RESULTS_SHEET]:
            raise OutputValidationError(
                f"Results workbook sheets are {workbook.sheetnames!r}, expected [{RESULTS_SHEET!r}]"
            )
        worksheet = workbook[RESULTS_SHEET]
        if worksheet.max_column != 2:
            raise OutputValidationError(
                f"Results workbook has {worksheet.max_column} columns, expected 2"
            )
        if worksheet.max_row != len(expected_rows) + 1:
            raise OutputValidationError(
                f"Results workbook has {worksheet.max_row - 1} data rows, "
                f"expected {len(expected_rows)}"
            )
        values = list(worksheet.iter_rows(values_only=True))
        if tuple(values[0]) != RESULT_HEADERS:
            raise OutputValidationError(f"Results workbook headers are {tuple(values[0])!r}")
        actual_rows = [
            (
                "" if row[0] is None else str(row[0]),
                None if row[1] in (None, "") else str(row[1]),
            )
            for row in values[1:]
        ]
        normalized_expected = [
            (_safe_excel_text(fsn), None if result is None else str(result))
            for fsn, result in expected_rows
        ]
        if actual_rows != normalized_expected:
            raise OutputValidationError(
                "Results workbook rows or source order do not match the projection"
            )
        results = [result for _, result in actual_rows]
        if definitive:
            if any(result not in {"Yes", "No"} for result in results):
                raise OutputValidationError("Official results contain a value other than Yes or No")
        elif any(result not in {None, "Yes", "No"} for result in results):
            raise OutputValidationError("Partial results contain an invalid value")
    except OutputValidationError:
        raise
    except (OSError, ValueError, KeyError) as exc:
        raise OutputValidationError(f"Unable to validate workbook {workbook_path}: {exc}") from exc
    finally:
        if workbook is not None:
            workbook.close()


def _validate_unresolved_workbook(
    path: Path,
    expected_rows: Sequence[_UnresolvedRow],
) -> None:
    workbook = None
    try:
        workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
        if workbook.sheetnames != [UNRESOLVED_SHEET]:
            raise OutputValidationError("Unresolved workbook has unexpected sheets")
        worksheet = workbook[UNRESOLVED_SHEET]
        if worksheet.max_column != len(UNRESOLVED_HEADERS):
            raise OutputValidationError("Unresolved workbook has unexpected columns")
        if worksheet.max_row != len(expected_rows) + 1:
            raise OutputValidationError("Unresolved workbook has wrong row count")
        values = list(worksheet.iter_rows(values_only=True))
        if tuple(values[0]) != UNRESOLVED_HEADERS:
            raise OutputValidationError("Unresolved workbook headers are invalid")
        for actual, expected in zip(values[1:], expected_rows, strict=True):
            expected_values = (
                _safe_excel_text(expected.original_fsn) or None,
                _safe_excel_text(expected.normalized_fsn or "") or None,
                expected.input_row,
                expected.status,
                expected.attempts,
                _safe_excel_text(expected.error_code or "") or None,
                _safe_excel_text(expected.error_message or "") or None,
            )
            if tuple(actual) != expected_values:
                raise OutputValidationError("Unresolved workbook content or order is invalid")
    except OutputValidationError:
        raise
    except (OSError, ValueError, KeyError) as exc:
        raise OutputValidationError(
            f"Unable to validate unresolved workbook {path}: {exc}"
        ) from exc
    finally:
        if workbook is not None:
            workbook.close()


def _atomic_write(
    destination: Path,
    writer: Callable[[Path], None],
    validator: Callable[[Path], None],
) -> None:
    """Write, fsync, validate, then atomically replace a same-directory target."""

    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w+b",
            prefix=f".{destination.stem}.",
            suffix=".tmp.xlsx",
            dir=destination.parent,
            delete=False,
        ) as handle:
            temporary = Path(handle.name)
        writer(temporary)
        # openpyxl has closed its ZIP archive. Force the complete archive to disk
        # before validating and exposing its final name.
        with temporary.open("r+b") as handle:
            handle.flush()
            os.fsync(handle.fileno())
        validator(temporary)
        os.replace(temporary, destination)
        temporary = None
    except ExportError:
        raise
    except (OSError, ValueError) as exc:
        raise ExportError(f"Atomic Excel export failed for {destination}: {exc}") from exc
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)
            # If Excel still locks the temp file, canonical SQLite state and the
            # previous destination remain safe; an operator can remove it later.


def _project(
    dataset: InputDataset,
    jobs: Mapping[str, JobRecord],
) -> tuple[list[tuple[str, str | None]], list[_UnresolvedRow]]:
    results: list[tuple[str, str | None]] = []
    unresolved: list[_UnresolvedRow] = []
    for row in dataset.rows:
        record = jobs.get(row.normalized_fsn) if row.normalized_fsn else None
        status = record.status.value.upper() if record is not None else None
        result = status.title() if status in DEFINITIVE_STATUSES else None
        results.append((row.original_fsn, result))
        if result is None:
            error_code: str | None
            message: str | None
            if row.validation_error is not None:
                error_code = row.validation_error.value
                unresolved_status = "INVALID_INPUT"
                message = "Input row does not contain a valid text FSN"
                attempts = 0
            elif record is None:
                error_code = "UNEXPECTED_ERROR"
                unresolved_status = "MISSING_CHECKPOINT"
                message = "No checkpoint job exists for normalized FSN"
                attempts = 0
            else:
                error_code = record.error_code
                unresolved_status = status or "UNKNOWN"
                message = record.error_message
                attempts = record.attempts
            unresolved.append(
                _UnresolvedRow(
                    original_fsn=row.original_fsn,
                    normalized_fsn=row.normalized_fsn,
                    input_row=row.row_number,
                    status=unresolved_status,
                    attempts=attempts,
                    error_code=None if error_code is None else str(error_code),
                    error_message=message,
                )
            )
    return results, unresolved


def export_results(
    store: StateStore,
    dataset: InputDataset | None = None,
    *,
    output_dir: str | Path = "output",
) -> ExportArtifacts:
    """Atomically export official results, or partial results plus errors.

    ``dataset`` may be omitted on resume; it is reconstructed from the input
    manifest stored in SQLite.  If both are available their workbook hashes must
    agree, preventing a projection against unrelated row ordering.
    """

    bound = store.get_bound_input()
    if dataset is None:
        dataset = bound
    elif bound is not None and bound.workbook_sha256 != dataset.workbook_sha256:
        raise ExportError("Dataset does not match the checkpoint input fingerprint")
    if dataset is None:
        raise ExportError("Checkpoint database has no bound input manifest")

    destination_dir = Path(output_dir).expanduser().resolve()
    source_path = dataset.path.expanduser().resolve()
    output_paths = {
        destination_dir / OFFICIAL_FILENAME,
        destination_dir / PARTIAL_FILENAME,
        destination_dir / UNRESOLVED_FILENAME,
    }
    if source_path in output_paths:
        raise ExportError("Output path collides with the immutable source workbook")
    projected, unresolved = _project(dataset, store.result_map())
    if not unresolved:
        official = destination_dir / OFFICIAL_FILENAME
        with _output_transaction(destination_dir):
            _atomic_write(
                official,
                lambda path: _write_results_workbook(path, projected),
                lambda path: validate_results_workbook(path, projected, definitive=True),
            )
            _remove_output(destination_dir / PARTIAL_FILENAME)
            _remove_output(destination_dir / UNRESOLVED_FILENAME)
        return ExportArtifacts(
            definitive=True,
            row_count=len(projected),
            unresolved_count=0,
            official_path=official,
        )

    partial = destination_dir / PARTIAL_FILENAME
    unresolved_path = destination_dir / UNRESOLVED_FILENAME
    with _output_transaction(destination_dir):
        # Publish the diagnostic member first and the operator-facing results
        # workbook last. The journal restores the exact previous output set if
        # either publication fails or the process dies before commit.
        _atomic_write(
            unresolved_path,
            lambda path: _write_unresolved_workbook(path, unresolved),
            lambda path: _validate_unresolved_workbook(path, unresolved),
        )
        _atomic_write(
            partial,
            lambda path: _write_results_workbook(path, projected),
            lambda path: validate_results_workbook(path, projected, definitive=False),
        )
        _remove_output(destination_dir / OFFICIAL_FILENAME)
    return ExportArtifacts(
        definitive=False,
        row_count=len(projected),
        unresolved_count=len(unresolved),
        partial_path=partial,
        unresolved_path=unresolved_path,
    )


export_from_store = export_results


__all__ = [
    "OFFICIAL_FILENAME",
    "PARTIAL_FILENAME",
    "RESULTS_SHEET",
    "RESULT_HEADERS",
    "UNRESOLVED_FILENAME",
    "ExportArtifacts",
    "ExportError",
    "OutputValidationError",
    "export_from_store",
    "export_results",
    "validate_results_workbook",
]
