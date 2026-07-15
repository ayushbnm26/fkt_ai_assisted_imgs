"""Validated, atomic three-value business projections of canonical SQLite state.

The operator workbook is always complete: unresolved technical states project to
``Can't Confirm`` and never to a blank or ``No``. Diagnostics remain separate
while every business workbook retains exactly two columns.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any, Final
from uuid import uuid4

from openpyxl import Workbook, load_workbook  # type: ignore[import-untyped]

from .config import resolve_timezone
from .models import InputDataset
from .run_lock import ProcessLock
from .state_store import DEFINITIVE_STATUSES, JobRecord, StateStore

RESULTS_SHEET: Final[str] = "Results"
RESULT_HEADERS: Final[tuple[str, str]] = (
    "FSN",
    "AI Assisted Image Present?",
)
OFFICIAL_FILENAME: Final[str] = "ai_assisted_results.xlsx"
# Kept so upgrades can retire obsolete pre-v2 output safely.
PARTIAL_FILENAME: Final[str] = "ai_assisted_results_partial.xlsx"
YES_ONLY_FILENAME: Final[str] = "ai_assisted_yes_only.xlsx"
NEWLY_DETECTED_FILENAME: Final[str] = "newly_detected_yes.xlsx"
NO_LONGER_DETECTED_FILENAME: Final[str] = "no_longer_detected_as_yes.xlsx"
RUN_MANIFEST_FILENAME: Final[str] = "run_manifest.json"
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
ALLOWED_RESULTS: Final[frozenset[str]] = frozenset({"Yes", "No", "Can't Confirm"})
_OUTPUT_FILENAMES: Final[tuple[str, ...]] = (
    OFFICIAL_FILENAME,
    PARTIAL_FILENAME,
    YES_ONLY_FILENAME,
    NEWLY_DETECTED_FILENAME,
    NO_LONGER_DETECTED_FILENAME,
    UNRESOLVED_FILENAME,
)
_TRANSACTION_FILENAMES: Final[tuple[str, ...]] = (
    *_OUTPUT_FILENAMES,
    RUN_MANIFEST_FILENAME,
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
        if name not in _TRANSACTION_FILENAMES or name in seen:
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
    valid_entry_sets = (set(_OUTPUT_FILENAMES), set(_TRANSACTION_FILENAMES))
    if seen not in valid_entry_sets:
        raise ExportError("Excel export transaction does not cover every output filename")
    entries.sort(key=lambda item: _TRANSACTION_FILENAMES.index(item.name))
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


def _begin_output_transaction(
    directory: Path,
    *,
    include_manifest: bool = False,
) -> _OutputTransaction:
    directory.mkdir(parents=True, exist_ok=True)
    _recover_output_transaction(directory)
    transaction_id = uuid4().hex
    entries: list[_TransactionEntry] = []
    try:
        output_names = _TRANSACTION_FILENAMES if include_manifest else _OUTPUT_FILENAMES
        for name in output_names:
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
def _output_transaction(directory: Path, *, include_manifest: bool = False) -> Iterator[None]:
    transaction = _begin_output_transaction(directory, include_manifest=include_manifest)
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
    official_path: Path
    yes_only_path: Path
    newly_detected_path: Path
    no_longer_detected_path: Path
    comparison_available: bool = False
    partial_path: Path | None = None
    unresolved_path: Path | None = None
    run_directory: Path | None = None
    latest_directory: Path | None = None

    @property
    def results_path(self) -> Path:
        return self.official_path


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
    rows: Sequence[tuple[str, str]],
) -> None:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = RESULTS_SHEET
    for column, header in enumerate(RESULT_HEADERS, start=1):
        _set_literal_cell(worksheet, 1, column, header)
    for output_row, (fsn, result) in enumerate(rows, start=2):
        _set_literal_cell(worksheet, output_row, 1, fsn)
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
    expected_rows: Sequence[tuple[str, str]],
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
        cell_rows = list(worksheet.iter_rows())
        values = [tuple(cell.value for cell in row) for row in cell_rows]
        if tuple(values[0]) != RESULT_HEADERS:
            raise OutputValidationError(f"Results workbook headers are {tuple(values[0])!r}")
        formula_cells = [
            cell.coordinate for row in cell_rows for cell in row if cell.data_type == "f"
        ]
        if formula_cells:
            raise OutputValidationError(
                f"Formula cells are forbidden in Results workbooks: {formula_cells[:5]!r}"
            )
        actual_rows = [
            (
                "" if row[0] is None else str(row[0]),
                "" if row[1] is None else str(row[1]),
            )
            for row in values[1:]
        ]
        normalized_expected = [
            (_safe_excel_text(fsn), str(result)) for fsn, result in expected_rows
        ]
        if actual_rows != normalized_expected:
            raise OutputValidationError(
                "Results workbook rows or source order do not match the projection"
            )
        results = [result for _, result in actual_rows]
        if definitive:
            if any(result not in {"Yes", "No"} for result in results):
                raise OutputValidationError("Official results contain a value other than Yes or No")
        elif any(result not in ALLOWED_RESULTS for result in results):
            raise OutputValidationError("Results contain a value outside the three-value contract")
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
) -> tuple[list[tuple[str, str]], list[_UnresolvedRow]]:
    results: list[tuple[str, str]] = []
    unresolved: list[_UnresolvedRow] = []
    for row in dataset.rows:
        record = jobs.get(row.normalized_fsn) if row.normalized_fsn else None
        status = record.status.value.upper() if record is not None else None
        result = status.title() if status in DEFINITIVE_STATUSES else "Can't Confirm"
        results.append((row.original_fsn, result))
        if result == "Can't Confirm":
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
    """Atomically export the full three-value report and current Yes-only report.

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

    projected, unresolved = _project(dataset, store.result_map())
    return _publish_bundle(
        destination_dir=Path(output_dir).expanduser().resolve(),
        source_path=dataset.path.expanduser().resolve(),
        projected=projected,
        unresolved=unresolved,
        newly_detected=(),
        no_longer_detected=(),
        comparison_available=False,
    )


def _publish_bundle(
    *,
    destination_dir: Path,
    source_path: Path,
    projected: Sequence[tuple[str, str]],
    unresolved: Sequence[_UnresolvedRow],
    newly_detected: Sequence[tuple[str, str]],
    no_longer_detected: Sequence[tuple[str, str]],
    comparison_available: bool,
    manifest: Mapping[str, Any] | None = None,
) -> ExportArtifacts:
    """Publish one self-consistent workbook generation under a durable journal."""

    paths = {name: destination_dir / name for name in _OUTPUT_FILENAMES}
    if source_path in set(paths.values()):
        raise ExportError("Output path collides with the immutable source workbook")
    yes_only = [item for item in projected if item[1] == "Yes"]
    definitive = not unresolved
    with _output_transaction(destination_dir, include_manifest=manifest is not None):
        if unresolved:
            _atomic_write(
                paths[UNRESOLVED_FILENAME],
                lambda path: _write_unresolved_workbook(path, unresolved),
                lambda path: _validate_unresolved_workbook(path, unresolved),
            )
        else:
            _remove_output(paths[UNRESOLVED_FILENAME])
        for filename, rows, only_definitive in (
            (NEWLY_DETECTED_FILENAME, newly_detected, True),
            (NO_LONGER_DETECTED_FILENAME, no_longer_detected, False),
            (YES_ONLY_FILENAME, yes_only, True),
        ):

            def write_rows(path: Path, values: Sequence[tuple[str, str]] = rows) -> None:
                _write_results_workbook(path, values)

            def validate_rows(
                path: Path,
                values: Sequence[tuple[str, str]] = rows,
                strict: bool = only_definitive,
            ) -> None:
                validate_results_workbook(path, values, definitive=strict)

            _atomic_write(
                paths[filename],
                write_rows,
                validate_rows,
            )
        # Publish the full business report last. Its presence marks a complete
        # workbook generation; rollback restores every previous public member.
        _atomic_write(
            paths[OFFICIAL_FILENAME],
            lambda path: _write_results_workbook(path, projected),
            lambda path: validate_results_workbook(path, projected, definitive=definitive),
        )
        _remove_output(paths[PARTIAL_FILENAME])
        if manifest is not None:
            # The manifest is the publication marker. Writing it last inside
            # the same rollback journal prevents a successful marker from
            # describing a partial or older workbook generation.
            _atomic_json(destination_dir / RUN_MANIFEST_FILENAME, manifest)
    return ExportArtifacts(
        definitive=definitive,
        row_count=len(projected),
        unresolved_count=len(unresolved),
        official_path=paths[OFFICIAL_FILENAME],
        yes_only_path=paths[YES_ONLY_FILENAME],
        newly_detected_path=paths[NEWLY_DETECTED_FILENAME],
        no_longer_detected_path=paths[NO_LONGER_DETECTED_FILENAME],
        comparison_available=comparison_available,
        unresolved_path=paths[UNRESOLVED_FILENAME] if unresolved else None,
    )


def _read_business_rows(path: Path) -> list[tuple[str, str]]:
    workbook = None
    try:
        workbook = load_workbook(path, read_only=True, data_only=False, keep_links=False)
        if workbook.sheetnames != [RESULTS_SHEET]:
            raise OutputValidationError(f"Unexpected worksheet contract in {path}")
        worksheet = workbook[RESULTS_SHEET]
        if worksheet.max_column != 2:
            raise OutputValidationError(f"Unexpected column count in {path}")
        values = list(worksheet.iter_rows())
        if not values or tuple(cell.value for cell in values[0]) != RESULT_HEADERS:
            raise OutputValidationError(f"Unexpected headers in {path}")
        rows: list[tuple[str, str]] = []
        for row in values[1:]:
            if any(cell.data_type == "f" for cell in row):
                raise OutputValidationError(f"Formula cell rejected in {path}")
            fsn = "" if row[0].value is None else str(row[0].value)
            result = "" if row[1].value is None else str(row[1].value)
            if result not in ALLOWED_RESULTS:
                raise OutputValidationError(f"Invalid result value in {path}: {result!r}")
            rows.append((fsn, result))
        return rows
    except OutputValidationError:
        raise
    except (OSError, ValueError, KeyError) as exc:
        raise OutputValidationError(f"Unable to read previous workbook {path}: {exc}") from exc
    finally:
        if workbook is not None:
            workbook.close()


def _previous_successful_run(runs_root: Path, current_name: str) -> tuple[Path, set[str]] | None:
    if not runs_root.exists():
        return None
    candidates = sorted(
        (
            item
            for item in runs_root.iterdir()
            if item.is_dir()
            and item.name < current_name
            and re.fullmatch(r"\d{8}T\d{6}[+-]\d{4}", item.name) is not None
        ),
        key=lambda item: item.name,
        reverse=True,
    )
    for directory in candidates:
        manifest_path = directory / RUN_MANIFEST_FILENAME
        results_path = directory / OFFICIAL_FILENAME
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if manifest.get("publication_status") != "successful":
                continue
            rows = _read_business_rows(results_path)
        except (OSError, json.JSONDecodeError, OutputValidationError):
            continue
        return directory, {fsn.strip().upper() for fsn, value in rows if value == "Yes"}
    return None


def _successful_manifest_timestamp(path: Path) -> str | None:
    """Return a strictly validated successful publication timestamp."""

    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(manifest, dict):
        return None
    timestamp = manifest.get("run_timestamp")
    if (
        manifest.get("publication_status") != "successful"
        or not isinstance(timestamp, str)
        or re.fullmatch(r"\d{8}T\d{6}[+-]\d{4}", timestamp) is None
    ):
        return None
    return timestamp


def _has_later_successful_publication(
    runs_root: Path,
    latest_dir: Path,
    current_name: str,
) -> bool:
    """Protect stable aliases from being rolled back by an old-day retry."""

    if runs_root.exists():
        for directory in runs_root.iterdir():
            if (
                directory.is_dir()
                and directory.name > current_name
                and re.fullmatch(r"\d{8}T\d{6}[+-]\d{4}", directory.name) is not None
                and _successful_manifest_timestamp(directory / RUN_MANIFEST_FILENAME)
                == directory.name
            ):
                return True
    latest_timestamp = _successful_manifest_timestamp(latest_dir / RUN_MANIFEST_FILENAME)
    return latest_timestamp is not None and latest_timestamp > current_name


def _comparison_rows(
    dataset: InputDataset,
    projected: Sequence[tuple[str, str]],
    previous_yes: set[str],
) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    current_by_fsn: dict[str, tuple[str, str]] = {}
    for row, (_, result) in zip(dataset.rows, projected, strict=True):
        if row.normalized_fsn is not None:
            current_by_fsn.setdefault(row.normalized_fsn, (row.original_fsn, result))
    newly = [
        value
        for fsn, value in current_by_fsn.items()
        if value[1] == "Yes" and fsn not in previous_yes
    ]
    no_longer = [
        value for fsn, value in current_by_fsn.items() if fsn in previous_yes and value[1] != "Yes"
    ]
    return newly, no_longer


def _atomic_json(path: Path, value: Mapping[str, Any]) -> None:
    encoded = (json.dumps(value, indent=2, sort_keys=True) + "\n").encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with NamedTemporaryFile(
            mode="w+b", prefix=f".{path.name}.", suffix=".tmp", dir=path.parent, delete=False
        ) as handle:
            temporary = Path(handle.name)
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    except OSError as exc:
        raise ExportError(f"Atomic JSON publication failed for {path}: {exc}") from exc
    finally:
        if temporary is not None:
            with suppress(OSError):
                temporary.unlink(missing_ok=True)


def ist_run_timestamp(timezone: str = "Asia/Kolkata") -> str:
    """Return a Windows-safe, sortable local run timestamp."""

    return datetime.now(resolve_timezone(timezone)).strftime("%Y%m%dT%H%M%S%z")


def export_daily_results(
    store: StateStore,
    dataset: InputDataset | None = None,
    *,
    output_root: str | Path = "output",
    run_timestamp: str | None = None,
    timezone: str = "Asia/Kolkata",
) -> ExportArtifacts:
    """Publish a timestamp-stable dated bundle and safely refresh newer latest aliases."""

    bound = store.get_bound_input()
    if dataset is None:
        dataset = bound
    elif bound is not None and bound.workbook_sha256 != dataset.workbook_sha256:
        raise ExportError("Dataset does not match the checkpoint input fingerprint")
    if dataset is None:
        raise ExportError("Checkpoint database has no bound input manifest")
    timestamp = run_timestamp or ist_run_timestamp(timezone)
    if re.fullmatch(r"\d{8}T\d{6}[+-]\d{4}", timestamp) is None:
        raise ExportError("run_timestamp must be YYYYMMDDTHHMMSS+HHMM")
    root = Path(output_root).expanduser().resolve()
    # Daily checkpoints have distinct locks, but all of them share the same
    # comparison history and stable latest aliases. Serialize that smaller
    # publication boundary so an older retry cannot race a newer run and win.
    with ProcessLock(root / ".daily-publication"):
        return _export_daily_results_locked(store, dataset, root, timestamp, timezone)


def _export_daily_results_locked(
    store: StateStore,
    dataset: InputDataset,
    root: Path,
    timestamp: str,
    timezone: str,
) -> ExportArtifacts:
    """Publish while the output-root generation lock is held."""

    runs_root = root / "runs"
    run_dir = runs_root / timestamp
    latest_dir = root / "latest"
    projected, unresolved = _project(dataset, store.result_map())
    previous = _previous_successful_run(runs_root, timestamp)
    comparison_available = previous is not None
    previous_yes = set() if previous is None else previous[1]
    newly, no_longer = (
        _comparison_rows(dataset, projected, previous_yes) if comparison_available else ([], [])
    )
    counts = {value: sum(result == value for _, result in projected) for value in ALLOWED_RESULTS}
    update_latest = not _has_later_successful_publication(runs_root, latest_dir, timestamp)
    manifest = {
        "publication_status": "successful",
        "run_timestamp": timestamp,
        "timezone": timezone,
        "input_workbook_sha256": dataset.workbook_sha256,
        "previous_successful_run": None if previous is None else previous[0].name,
        "comparison_available": comparison_available,
        "comparison_note": (
            None
            if comparison_available
            else "No previous successful daily run was available for comparison."
        ),
        "row_count": len(projected),
        "result_counts": counts,
        "newly_detected_count": len(newly),
        "no_longer_detected_count": len(no_longer),
        "latest_alias_updated": update_latest,
    }
    run_artifacts = _publish_bundle(
        destination_dir=run_dir,
        source_path=dataset.path.expanduser().resolve(),
        projected=projected,
        unresolved=unresolved,
        newly_detected=newly,
        no_longer_detected=no_longer,
        comparison_available=comparison_available,
        manifest=manifest,
    )
    if update_latest:
        _publish_bundle(
            destination_dir=latest_dir,
            source_path=dataset.path.expanduser().resolve(),
            projected=projected,
            unresolved=unresolved,
            newly_detected=newly,
            no_longer_detected=no_longer,
            comparison_available=comparison_available,
            manifest=manifest,
        )
    return ExportArtifacts(
        definitive=run_artifacts.definitive,
        row_count=run_artifacts.row_count,
        unresolved_count=run_artifacts.unresolved_count,
        official_path=run_artifacts.official_path,
        yes_only_path=run_artifacts.yes_only_path,
        newly_detected_path=run_artifacts.newly_detected_path,
        no_longer_detected_path=run_artifacts.no_longer_detected_path,
        comparison_available=comparison_available,
        unresolved_path=run_artifacts.unresolved_path,
        run_directory=run_dir,
        latest_directory=latest_dir if update_latest else None,
    )


export_from_store = export_results


__all__ = [
    "NEWLY_DETECTED_FILENAME",
    "NO_LONGER_DETECTED_FILENAME",
    "OFFICIAL_FILENAME",
    "PARTIAL_FILENAME",
    "RESULTS_SHEET",
    "RESULT_HEADERS",
    "UNRESOLVED_FILENAME",
    "YES_ONLY_FILENAME",
    "ExportArtifacts",
    "ExportError",
    "OutputValidationError",
    "export_daily_results",
    "export_from_store",
    "export_results",
    "ist_run_timestamp",
    "validate_results_workbook",
]
