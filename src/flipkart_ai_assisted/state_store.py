"""SQLite-backed canonical state for restartable per-FSN processing.

Every state transition is a short ``BEGIN IMMEDIATE`` transaction.  SQLite is
configured for WAL journalling and ``synchronous=FULL`` so a returned completion
is already durable; Excel files are only projections of this database.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator, Mapping
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import RLock
from typing import Any, Final
from uuid import uuid4

from .models import ErrorCode, InputDataset, InputRow, JobStatus

SCHEMA_VERSION: Final[int] = 1
DEFINITIVE_STATUSES: Final[frozenset[str]] = frozenset({"YES", "NO"})
RETRYABLE_STATUSES: Final[frozenset[str]] = frozenset({"PENDING", "RETRYABLE_ERROR", "PARTIAL"})
FAILURE_STATUSES: Final[frozenset[str]] = frozenset(
    {"RETRYABLE_ERROR", "TERMINAL_ERROR", "BLOCKED", "PARTIAL"}
)
ALL_STATUSES: Final[tuple[str, ...]] = (
    "PENDING",
    "IN_PROGRESS",
    "YES",
    "NO",
    "RETRYABLE_ERROR",
    "TERMINAL_ERROR",
    "BLOCKED",
    "PARTIAL",
)


class StateStoreError(RuntimeError):
    """Base class for durable state failures."""


class InputFingerprintMismatch(StateStoreError):
    """Checkpoint state belongs to a materially different input or run config."""


class StateTransitionError(StateStoreError):
    """A requested transition would violate a definitive-result invariant."""


@dataclass(frozen=True, slots=True)
class JobRecord:
    """Current canonical state for one unique normalized FSN."""

    fsn: str
    status: JobStatus
    attempts: int
    error_code: str | None
    error_message: str | None
    stage: str | None
    retryable: bool | None
    started_at: str | None
    heartbeat_at: str | None
    completed_at: str | None
    updated_at: str
    evidence: Mapping[str, Any]

    @property
    def definitive(self) -> bool:
        return _enum_text(self.status) in DEFINITIVE_STATUSES

    @property
    def result(self) -> str | None:
        value = _enum_text(self.status)
        return value.title() if value in DEFINITIVE_STATUSES else None


@dataclass(frozen=True, slots=True)
class OcrCacheRecord:
    """OCR evidence for exact image bytes under one detector fingerprint."""

    image_sha256: str
    ocr_fingerprint: str
    detected: bool
    evidence: Mapping[str, Any]
    elapsed_ms: float | None
    created_at: str
    updated_at: str


@dataclass(frozen=True, slots=True)
class ImageStateRecord:
    fsn: str
    image_index: int
    normalized_url_hash: str | None
    image_sha256: str | None
    status: str
    ocr_fingerprint: str | None
    ocr_detected: bool | None
    elapsed_ms: float | None
    evidence: Mapping[str, Any]


def _enum_text(value: object) -> str:
    raw = getattr(value, "value", value)
    return str(raw).strip().upper()


def _utc_now(now: datetime | None = None) -> datetime:
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    return moment.astimezone(UTC)


def _timestamp(now: datetime | None = None) -> str:
    return _utc_now(now).isoformat(timespec="microseconds")


def _json_dump(value: Mapping[str, Any] | None) -> str:
    return json.dumps(
        dict(value or {}),
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )


def _json_load(value: str | None) -> Mapping[str, Any]:
    if not value:
        return {}
    decoded = json.loads(value)
    return decoded if isinstance(decoded, dict) else {"value": decoded}


def _sanitize_message(message: str | None, *, limit: int = 4096) -> str | None:
    if message is None:
        return None
    # Database diagnostics must remain bounded and single-record friendly.
    compact = " ".join(str(message).replace("\x00", "").splitlines()).strip()
    return compact[:limit]


class StateStore:
    """Single-writer-friendly durable store with idempotent state transitions."""

    def __init__(self, path: str | Path, *, busy_timeout_ms: int = 30_000) -> None:
        if busy_timeout_ms < 1:
            raise ValueError("busy_timeout_ms must be positive")
        self.path = Path(path).expanduser().resolve()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = RLock()
        self._closed = False
        try:
            self._connection = sqlite3.connect(
                self.path,
                timeout=busy_timeout_ms / 1000,
                isolation_level=None,
                check_same_thread=False,
            )
            self._connection.row_factory = sqlite3.Row
            self._configure(busy_timeout_ms)
            self._create_schema()
        except sqlite3.Error as exc:
            raise StateStoreError(f"Unable to open checkpoint database {self.path}: {exc}") from exc

    def _configure(self, busy_timeout_ms: int) -> None:
        # WAL permits readers (progress/export) while the controlled writer commits.
        # FULL is intentionally stronger than NORMAL: completion is never announced
        # before SQLite has performed its durable sync work.
        mode = self._connection.execute("PRAGMA journal_mode=WAL").fetchone()[0]
        if str(mode).casefold() != "wal":
            raise StateStoreError(f"SQLite refused WAL mode for {self.path}: {mode}")
        self._connection.execute("PRAGMA synchronous=FULL")
        self._connection.execute("PRAGMA foreign_keys=ON")
        self._connection.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        self._connection.execute("PRAGMA wal_autocheckpoint=1000")
        self._connection.execute("PRAGMA trusted_schema=OFF")

    def _create_schema(self) -> None:
        statuses = ",".join(f"'{value}'" for value in ALL_STATUSES)
        self._connection.executescript(
            f"""
            CREATE TABLE IF NOT EXISTS metadata (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS input_manifest (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                source_path TEXT NOT NULL,
                workbook_sha256 TEXT NOT NULL,
                sheet_name TEXT NOT NULL,
                headers_json TEXT NOT NULL,
                normalized_count INTEGER NOT NULL,
                duplicate_count INTEGER NOT NULL,
                empty_count INTEGER NOT NULL,
                invalid_count INTEGER NOT NULL,
                run_configuration_fingerprint TEXT NOT NULL,
                application_version TEXT NOT NULL,
                ocr_version TEXT NOT NULL,
                extraction_adapter_version TEXT NOT NULL,
                run_id TEXT NOT NULL,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS input_rows (
                position INTEGER PRIMARY KEY,
                row_number INTEGER NOT NULL UNIQUE,
                original_fsn TEXT NOT NULL,
                normalized_fsn TEXT,
                validation_error TEXT
            );

            CREATE TABLE IF NOT EXISTS jobs (
                fsn TEXT PRIMARY KEY,
                ordinal INTEGER NOT NULL UNIQUE,
                status TEXT NOT NULL CHECK (status IN ({statuses})),
                attempts INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
                error_code TEXT,
                error_message TEXT,
                stage TEXT,
                retryable INTEGER CHECK (retryable IN (0, 1)),
                started_at TEXT,
                heartbeat_at TEXT,
                completed_at TEXT,
                updated_at TEXT NOT NULL,
                evidence_json TEXT NOT NULL DEFAULT '{{}}'
            );

            CREATE TABLE IF NOT EXISTS job_attempts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                fsn TEXT NOT NULL REFERENCES jobs(fsn) ON DELETE CASCADE,
                attempt_number INTEGER NOT NULL CHECK (attempt_number > 0),
                started_at TEXT NOT NULL,
                ended_at TEXT,
                status TEXT NOT NULL CHECK (status IN ({statuses})),
                stage TEXT,
                error_code TEXT,
                error_message TEXT,
                retryable INTEGER CHECK (retryable IN (0, 1)),
                details_json TEXT NOT NULL DEFAULT '{{}}',
                UNIQUE (fsn, attempt_number)
            );

            CREATE TABLE IF NOT EXISTS image_state (
                fsn TEXT NOT NULL REFERENCES jobs(fsn) ON DELETE CASCADE,
                image_index INTEGER NOT NULL CHECK (image_index >= 0),
                normalized_url_hash TEXT,
                image_sha256 TEXT,
                status TEXT NOT NULL,
                ocr_fingerprint TEXT,
                ocr_detected INTEGER CHECK (ocr_detected IN (0, 1)),
                elapsed_ms REAL,
                evidence_json TEXT NOT NULL DEFAULT '{{}}',
                updated_at TEXT NOT NULL,
                PRIMARY KEY (fsn, image_index)
            );

            CREATE TABLE IF NOT EXISTS ocr_cache (
                image_sha256 TEXT NOT NULL,
                ocr_fingerprint TEXT NOT NULL,
                detected INTEGER NOT NULL CHECK (detected IN (0, 1)),
                evidence_json TEXT NOT NULL,
                elapsed_ms REAL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (image_sha256, ocr_fingerprint)
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_status_ordinal
                ON jobs(status, ordinal);
            CREATE INDEX IF NOT EXISTS idx_jobs_heartbeat
                ON jobs(status, heartbeat_at);
            CREATE INDEX IF NOT EXISTS idx_image_sha256
                ON image_state(image_sha256);
            """
        )
        existing = self._connection.execute(
            "SELECT value FROM metadata WHERE key='schema_version'"
        ).fetchone()
        if existing is None:
            self._connection.execute(
                "INSERT INTO metadata(key, value) VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )
        elif int(existing[0]) != SCHEMA_VERSION:
            raise StateStoreError(
                f"Unsupported checkpoint schema {existing[0]}; expected {SCHEMA_VERSION}"
            )

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        self.close()

    def _ensure_open(self) -> None:
        if self._closed:
            raise StateStoreError("Checkpoint database is closed")

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialize a short write and guarantee all-or-nothing state changes."""

        with self._lock:
            self._ensure_open()
            try:
                self._connection.execute("BEGIN IMMEDIATE")
                yield self._connection
                self._connection.execute("COMMIT")
            except sqlite3.Error as exc:
                if self._connection.in_transaction:
                    with suppress(sqlite3.Error):
                        self._connection.execute("ROLLBACK")
                raise StateStoreError(f"Checkpoint transaction failed: {exc}") from exc
            except BaseException:
                if self._connection.in_transaction:
                    with suppress(sqlite3.Error):
                        self._connection.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            if self._closed:
                return
            try:
                # PASSIVE avoids blocking a concurrent read-only exporter. WAL
                # commits themselves are already durable under synchronous=FULL.
                self._connection.execute("PRAGMA wal_checkpoint(PASSIVE)")
            finally:
                self._connection.close()
                self._closed = True

    def flush(self) -> None:
        """Checkpoint committed WAL pages where possible without losing state."""

        with self._lock:
            self._ensure_open()
            self._connection.execute("PRAGMA wal_checkpoint(FULL)")

    def pragma_value(self, name: str) -> object:
        """Expose a small diagnostic surface used by health checks and tests."""

        if not name.replace("_", "").isalnum():
            raise ValueError("Invalid PRAGMA name")
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(f"PRAGMA {name}").fetchone()
            return None if row is None else row[0]

    def set_metadata(self, key: str, value: str) -> None:
        """Persist small operator/run metadata outside the immutable manifest."""

        if not key or len(key) > 128:
            raise ValueError("Metadata key must contain 1-128 characters")
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO metadata(key, value) VALUES(?, ?)
                ON CONFLICT(key) DO UPDATE SET value=excluded.value
                """,
                (key, str(value)),
            )

    def get_metadata(self, key: str) -> str | None:
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                "SELECT value FROM metadata WHERE key=?", (key,)
            ).fetchone()
        return None if row is None else str(row[0])

    def bind_input(
        self,
        dataset: InputDataset,
        *,
        run_configuration_fingerprint: str = "",
        application_version: str = "",
        ocr_version: str = "",
        extraction_adapter_version: str = "",
        run_id: str | None = None,
    ) -> None:
        """Bind an immutable input manifest and idempotently seed unique jobs.

        A different workbook hash or supplied configuration fingerprint is a hard
        error.  This prevents a resume command from applying old definitive results
        to rows from a new workbook.
        """

        now = _timestamp()
        with self._transaction() as connection:
            existing = connection.execute("SELECT * FROM input_manifest WHERE id=1").fetchone()
            if existing is not None:
                if existing["workbook_sha256"] != dataset.workbook_sha256:
                    raise InputFingerprintMismatch(
                        "Checkpoint workbook hash does not match the requested input"
                    )
                compatibility_values = (
                    ("application version", application_version, existing["application_version"]),
                    (
                        "run configuration",
                        run_configuration_fingerprint,
                        existing["run_configuration_fingerprint"],
                    ),
                    ("OCR version", ocr_version, existing["ocr_version"]),
                    (
                        "extraction adapter version",
                        extraction_adapter_version,
                        existing["extraction_adapter_version"],
                    ),
                )
                for label, requested, stored in compatibility_values:
                    # Empty means "inspect/export only". A run that supplies a
                    # fingerprint must exactly match, including rejecting a legacy
                    # checkpoint that never recorded one.
                    if requested and stored != requested:
                        raise InputFingerprintMismatch(
                            f"Checkpoint {label} fingerprint is incompatible"
                        )
                row_count = connection.execute("SELECT COUNT(*) FROM input_rows").fetchone()[0]
                if row_count != len(dataset.rows):
                    raise InputFingerprintMismatch(
                        "Checkpoint input manifest is internally inconsistent"
                    )
                self._seed_jobs(connection, dataset.unique_fsns, now)
                return

            unbound_jobs = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            if unbound_jobs:
                raise InputFingerprintMismatch(
                    "Checkpoint contains unbound probe jobs; use a fresh workbook checkpoint"
                )

            connection.execute(
                """
                INSERT INTO input_manifest(
                    id, source_path, workbook_sha256, sheet_name, headers_json,
                    normalized_count, duplicate_count, empty_count, invalid_count,
                    run_configuration_fingerprint, application_version, ocr_version,
                    extraction_adapter_version, run_id, created_at
                ) VALUES(1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(dataset.path),
                    dataset.workbook_sha256,
                    dataset.sheet_name,
                    json.dumps(list(dataset.headers), ensure_ascii=True),
                    len(dataset.unique_fsns),
                    dataset.duplicate_count,
                    dataset.empty_count,
                    dataset.invalid_count,
                    run_configuration_fingerprint,
                    application_version,
                    ocr_version,
                    extraction_adapter_version,
                    run_id or uuid4().hex,
                    now,
                ),
            )
            connection.executemany(
                """
                INSERT INTO input_rows(
                    position, row_number, original_fsn, normalized_fsn,
                    validation_error
                ) VALUES(?, ?, ?, ?, ?)
                """,
                [
                    (
                        position,
                        row.row_number,
                        row.original_fsn,
                        row.normalized_fsn,
                        None if row.validation_error is None else _enum_text(row.validation_error),
                    )
                    for position, row in enumerate(dataset.rows)
                ],
            )
            self._seed_jobs(connection, dataset.unique_fsns, now)

    register_input = bind_input

    @staticmethod
    def _seed_jobs(
        connection: sqlite3.Connection,
        fsns: Iterable[str],
        now: str,
    ) -> None:
        connection.executemany(
            """
            INSERT INTO jobs(fsn, ordinal, status, updated_at)
            VALUES(?, ?, 'PENDING', ?)
            ON CONFLICT(fsn) DO NOTHING
            """,
            [(fsn, ordinal, now) for ordinal, fsn in enumerate(fsns)],
        )

    def seed_jobs(self, fsns: Iterable[str]) -> None:
        """Idempotently add jobs when a caller does not use an input manifest."""

        fsn_list = tuple(dict.fromkeys(fsns))
        now = _timestamp()
        with self._transaction() as connection:
            base = connection.execute("SELECT COALESCE(MAX(ordinal), -1) + 1 FROM jobs").fetchone()[
                0
            ]
            connection.executemany(
                """
                INSERT INTO jobs(fsn, ordinal, status, updated_at)
                VALUES(?, ?, 'PENDING', ?)
                ON CONFLICT(fsn) DO NOTHING
                """,
                [(fsn, base + offset, now) for offset, fsn in enumerate(fsn_list)],
            )

    def get_bound_input(self) -> InputDataset | None:
        """Reconstruct the canonical manifest for export/resume commands."""

        with self._lock:
            self._ensure_open()
            manifest = self._connection.execute(
                "SELECT * FROM input_manifest WHERE id=1"
            ).fetchone()
            if manifest is None:
                return None
            source_rows = self._connection.execute(
                "SELECT * FROM input_rows ORDER BY position"
            ).fetchall()

        rows: list[InputRow] = []
        unique_fsns: list[str] = []
        seen: set[str] = set()
        for row in source_rows:
            raw_error = row["validation_error"]
            error: ErrorCode | None = None
            if raw_error:
                try:
                    error = ErrorCode(raw_error)
                except ValueError:
                    # A schema created by a newer application should remain
                    # inspectable, even if this process does not know that enum.
                    error = ErrorCode.INVALID_FSN
            item = InputRow(
                row_number=row["row_number"],
                original_fsn=row["original_fsn"],
                normalized_fsn=row["normalized_fsn"],
                validation_error=error,
            )
            rows.append(item)
            if item.normalized_fsn and item.normalized_fsn not in seen:
                seen.add(item.normalized_fsn)
                unique_fsns.append(item.normalized_fsn)
        return InputDataset(
            path=Path(manifest["source_path"]),
            workbook_sha256=manifest["workbook_sha256"],
            sheet_name=manifest["sheet_name"],
            headers=tuple(json.loads(manifest["headers_json"])),
            rows=tuple(rows),
            unique_fsns=tuple(unique_fsns),
            duplicate_count=manifest["duplicate_count"],
            empty_count=manifest["empty_count"],
            invalid_count=manifest["invalid_count"],
        )

    def claim_job(
        self,
        fsn: str,
        *,
        max_attempts: int | None = None,
        now: datetime | None = None,
    ) -> JobRecord | None:
        """Atomically claim eligible work and start a numbered attempt."""

        if max_attempts is not None and max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        stamp = _timestamp(now)
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE fsn=?", (fsn,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown FSN: {fsn}")
            if row["status"] not in RETRYABLE_STATUSES:
                return None
            if max_attempts is not None and row["attempts"] >= max_attempts:
                return None
            attempt = row["attempts"] + 1
            connection.execute(
                """
                UPDATE jobs SET
                    status='IN_PROGRESS', attempts=?, error_code=NULL,
                    error_message=NULL, stage=NULL, retryable=NULL,
                    started_at=?, heartbeat_at=?, completed_at=NULL,
                    updated_at=?, evidence_json='{}'
                WHERE fsn=?
                """,
                (attempt, stamp, stamp, stamp, fsn),
            )
            connection.execute(
                """
                INSERT INTO job_attempts(
                    fsn, attempt_number, started_at, status
                ) VALUES(?, ?, ?, 'IN_PROGRESS')
                """,
                (fsn, attempt, stamp),
            )
            claimed = connection.execute("SELECT * FROM jobs WHERE fsn=?", (fsn,)).fetchone()
        return self._job_from_row(claimed)

    def claim_next(
        self,
        *,
        max_attempts: int | None = None,
        now: datetime | None = None,
    ) -> JobRecord | None:
        """Claim the earliest eligible input job in a single transaction."""

        if max_attempts is not None and max_attempts < 1:
            raise ValueError("max_attempts must be positive")
        stamp = _timestamp(now)
        with self._transaction() as connection:
            if max_attempts is None:
                row = connection.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status IN ('PENDING','RETRYABLE_ERROR','PARTIAL')
                    ORDER BY ordinal LIMIT 1
                    """
                ).fetchone()
            else:
                row = connection.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status IN ('PENDING','RETRYABLE_ERROR','PARTIAL')
                      AND attempts < ?
                    ORDER BY ordinal LIMIT 1
                    """,
                    (max_attempts,),
                ).fetchone()
            if row is None:
                return None
            attempt = row["attempts"] + 1
            connection.execute(
                """
                UPDATE jobs SET status='IN_PROGRESS', attempts=?, error_code=NULL,
                    error_message=NULL, stage=NULL, retryable=NULL,
                    started_at=?, heartbeat_at=?, completed_at=NULL,
                    updated_at=?, evidence_json='{}'
                WHERE fsn=?
                """,
                (attempt, stamp, stamp, stamp, row["fsn"]),
            )
            connection.execute(
                """
                INSERT INTO job_attempts(fsn, attempt_number, started_at, status)
                VALUES(?, ?, ?, 'IN_PROGRESS')
                """,
                (row["fsn"], attempt, stamp),
            )
            claimed = connection.execute("SELECT * FROM jobs WHERE fsn=?", (row["fsn"],)).fetchone()
        return self._job_from_row(claimed)

    def heartbeat(self, fsn: str, *, now: datetime | None = None) -> bool:
        stamp = _timestamp(now)
        with self._transaction() as connection:
            cursor = connection.execute(
                """
                UPDATE jobs SET heartbeat_at=?, updated_at=?
                WHERE fsn=? AND status='IN_PROGRESS'
                """,
                (stamp, stamp, fsn),
            )
            return cursor.rowcount == 1

    def _ensure_attempt(
        self,
        connection: sqlite3.Connection,
        row: sqlite3.Row,
        stamp: str,
    ) -> int:
        """Create an implicit attempt for direct integration/test completions."""

        attempt = int(row["attempts"])
        if attempt > 0:
            return attempt
        attempt = 1
        connection.execute(
            "UPDATE jobs SET attempts=1, started_at=? WHERE fsn=?",
            (stamp, row["fsn"]),
        )
        connection.execute(
            """
            INSERT INTO job_attempts(fsn, attempt_number, started_at, status)
            VALUES(?, 1, ?, 'IN_PROGRESS')
            """,
            (row["fsn"], stamp),
        )
        return attempt

    def complete_job(
        self,
        fsn: str,
        result: JobStatus | str,
        *,
        evidence: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> JobRecord:
        """Durably commit a definitive result without allowing later reversal."""

        status = _enum_text(result)
        if status not in DEFINITIVE_STATUSES:
            raise ValueError("A completed result must be YES or NO")
        stamp = _timestamp(now)
        evidence_json = _json_dump(evidence)
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE fsn=?", (fsn,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown FSN: {fsn}")
            if row["status"] in DEFINITIVE_STATUSES:
                if row["status"] != status:
                    raise StateTransitionError(
                        f"Refusing to change definitive {fsn} result from "
                        f"{row['status']} to {status}"
                    )
                return self._job_from_row(row)
            attempt = self._ensure_attempt(connection, row, stamp)
            connection.execute(
                """
                UPDATE jobs SET status=?, error_code=NULL, error_message=NULL,
                    stage='complete', retryable=0, heartbeat_at=?, completed_at=?,
                    updated_at=?, evidence_json=?
                WHERE fsn=?
                """,
                (status, stamp, stamp, stamp, evidence_json, fsn),
            )
            connection.execute(
                """
                UPDATE job_attempts SET ended_at=?, status=?, stage='complete',
                    retryable=0, details_json=?
                WHERE fsn=? AND attempt_number=?
                """,
                (stamp, status, evidence_json, fsn, attempt),
            )
            completed = connection.execute("SELECT * FROM jobs WHERE fsn=?", (fsn,)).fetchone()
        return self._job_from_row(completed)

    mark_complete = complete_job
    record_result = complete_job

    def fail_job(
        self,
        fsn: str,
        status: JobStatus | str,
        error_code: ErrorCode | str,
        error_message: str,
        *,
        stage: str | None = None,
        retryable: bool | None = None,
        details: Mapping[str, Any] | None = None,
        now: datetime | None = None,
    ) -> JobRecord:
        """Commit an explicit unresolved status and structured error."""

        status_text = _enum_text(status)
        if status_text not in FAILURE_STATUSES:
            raise ValueError(f"Invalid failure status: {status_text}")
        if retryable is None:
            retryable = status_text in {"RETRYABLE_ERROR", "PARTIAL"}
        code = _enum_text(error_code)
        message = _sanitize_message(error_message)
        stamp = _timestamp(now)
        details_json = _json_dump(details)
        with self._transaction() as connection:
            row = connection.execute("SELECT * FROM jobs WHERE fsn=?", (fsn,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown FSN: {fsn}")
            if row["status"] in DEFINITIVE_STATUSES:
                # Retries racing with a committed definitive result must never
                # demote that result back into an error state.
                return self._job_from_row(row)
            attempt = self._ensure_attempt(connection, row, stamp)
            connection.execute(
                """
                UPDATE jobs SET status=?, error_code=?, error_message=?, stage=?,
                    retryable=?, heartbeat_at=?, completed_at=?, updated_at=?,
                    evidence_json=? WHERE fsn=?
                """,
                (
                    status_text,
                    code,
                    message,
                    stage,
                    int(retryable),
                    stamp,
                    stamp,
                    stamp,
                    details_json,
                    fsn,
                ),
            )
            connection.execute(
                """
                UPDATE job_attempts SET ended_at=?, status=?, stage=?,
                    error_code=?, error_message=?, retryable=?, details_json=?
                WHERE fsn=? AND attempt_number=?
                """,
                (
                    stamp,
                    status_text,
                    stage,
                    code,
                    message,
                    int(retryable),
                    details_json,
                    fsn,
                    attempt,
                ),
            )
            failed = connection.execute("SELECT * FROM jobs WHERE fsn=?", (fsn,)).fetchone()
        return self._job_from_row(failed)

    mark_failed = fail_job

    def reclaim_stale_in_progress(
        self,
        stale_after_seconds: float,
        *,
        now: datetime | None = None,
    ) -> tuple[str, ...]:
        """Turn abandoned work into retryable errors in one recovery transaction."""

        if stale_after_seconds < 0:
            raise ValueError("stale_after_seconds cannot be negative")
        moment = _utc_now(now)
        stamp = _timestamp(moment)
        cutoff = _timestamp(moment - timedelta(seconds=stale_after_seconds))
        with self._transaction() as connection:
            stale = connection.execute(
                """
                SELECT fsn, attempts FROM jobs
                WHERE status='IN_PROGRESS'
                  AND COALESCE(heartbeat_at, started_at, updated_at) <= ?
                ORDER BY ordinal
                """,
                (cutoff,),
            ).fetchall()
            for row in stale:
                message = "Recovered abandoned IN_PROGRESS work after restart"
                connection.execute(
                    """
                    UPDATE jobs SET status='RETRYABLE_ERROR',
                        error_code='UNEXPECTED_ERROR', error_message=?,
                        stage='recovery', retryable=1, completed_at=?, updated_at=?
                    WHERE fsn=? AND status='IN_PROGRESS'
                    """,
                    (message, stamp, stamp, row["fsn"]),
                )
                connection.execute(
                    """
                    UPDATE job_attempts SET ended_at=?, status='RETRYABLE_ERROR',
                        stage='recovery', error_code='UNEXPECTED_ERROR',
                        error_message=?, retryable=1
                    WHERE fsn=? AND attempt_number=?
                    """,
                    (stamp, message, row["fsn"], row["attempts"]),
                )
        return tuple(row["fsn"] for row in stale)

    recover_stale_jobs = reclaim_stale_in_progress

    def reset_retryable_errors(self, *, max_attempts: int | None = None) -> int:
        """Queue retryable errors while preserving their attempt history."""

        with self._transaction() as connection:
            if max_attempts is None:
                cursor = connection.execute(
                    """
                    UPDATE jobs SET status='PENDING', updated_at=?
                    WHERE status='RETRYABLE_ERROR'
                    """,
                    (_timestamp(),),
                )
            else:
                if max_attempts < 1:
                    raise ValueError("max_attempts must be positive")
                cursor = connection.execute(
                    """
                    UPDATE jobs SET status='PENDING', updated_at=?
                    WHERE status='RETRYABLE_ERROR' AND attempts < ?
                    """,
                    (_timestamp(), max_attempts),
                )
            return cursor.rowcount

    def requeue_unresolved(self, fsns: Iterable[str]) -> tuple[str, ...]:
        """Queue selected unresolved jobs without ever demoting definitive work.

        ``BLOCKED`` and ``TERMINAL_ERROR`` are deliberately eligible here: a
        controlled second pass may use a fresh HTTP/browser session and more
        conservative runtime limits after the first pass has exhausted its
        normal path. Existing attempts and their immutable evidence remain
        intact. ``IN_PROGRESS`` is not reclaimed implicitly; callers holding the
        process lock must first use :meth:`reclaim_stale_in_progress` when they
        know the previous owner is gone.

        The returned tuple preserves the caller's order and contains only jobs
        that are safely claimable as ``PENDING`` after this transaction.
        """

        selected = tuple(dict.fromkeys(fsns))
        if not selected:
            return ()
        if any(not isinstance(fsn, str) or not fsn for fsn in selected):
            raise ValueError("Requeued FSNs must be non-empty strings")

        stamp = _timestamp()
        with self._transaction() as connection:
            rows = connection.execute("SELECT fsn, status FROM jobs").fetchall()
            statuses = {str(row["fsn"]): str(row["status"]) for row in rows}
            missing = [fsn for fsn in selected if fsn not in statuses]
            if missing:
                raise KeyError(f"Unknown FSN(s): {', '.join(missing)}")

            eligible = tuple(
                fsn
                for fsn in selected
                if statuses[fsn] not in DEFINITIVE_STATUSES
                and statuses[fsn] != JobStatus.IN_PROGRESS.value
            )
            connection.executemany(
                """
                UPDATE jobs SET status='PENDING', retryable=1,
                    completed_at=NULL, updated_at=?
                WHERE fsn=?
                  AND status NOT IN ('YES', 'NO', 'IN_PROGRESS')
                """,
                [(stamp, fsn) for fsn in eligible],
            )
        return eligible

    def get_job(self, fsn: str) -> JobRecord | None:
        with self._lock:
            self._ensure_open()
            row = self._connection.execute("SELECT * FROM jobs WHERE fsn=?", (fsn,)).fetchone()
        return None if row is None else self._job_from_row(row)

    def list_jobs(
        self,
        statuses: Iterable[JobStatus | str] | None = None,
    ) -> tuple[JobRecord, ...]:
        with self._lock:
            self._ensure_open()
            if statuses is None:
                rows = self._connection.execute("SELECT * FROM jobs ORDER BY ordinal").fetchall()
            else:
                values = tuple(_enum_text(value) for value in statuses)
                if not values:
                    return ()
                placeholders = ",".join("?" for _ in values)
                rows = self._connection.execute(
                    f"SELECT * FROM jobs WHERE status IN ({placeholders}) ORDER BY ordinal",
                    values,
                ).fetchall()
        return tuple(self._job_from_row(row) for row in rows)

    def result_map(self) -> dict[str, JobRecord]:
        return {record.fsn: record for record in self.list_jobs()}

    def job_counts(self) -> dict[str, int]:
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                "SELECT status, COUNT(*) AS count FROM jobs GROUP BY status"
            ).fetchall()
        counts = {status: 0 for status in ALL_STATUSES}
        counts.update({row["status"]: row["count"] for row in rows})
        return counts

    @staticmethod
    def _job_from_row(row: sqlite3.Row) -> JobRecord:
        return JobRecord(
            fsn=row["fsn"],
            status=JobStatus(row["status"]),
            attempts=row["attempts"],
            error_code=row["error_code"],
            error_message=row["error_message"],
            stage=row["stage"],
            retryable=None if row["retryable"] is None else bool(row["retryable"]),
            started_at=row["started_at"],
            heartbeat_at=row["heartbeat_at"],
            completed_at=row["completed_at"],
            updated_at=row["updated_at"],
            evidence=_json_load(row["evidence_json"]),
        )

    def save_image_state(
        self,
        fsn: str,
        image_index: int,
        status: str,
        *,
        normalized_url_hash: str | None = None,
        image_sha256: str | None = None,
        ocr_fingerprint: str | None = None,
        ocr_detected: bool | None = None,
        elapsed_ms: float | None = None,
        evidence: Mapping[str, Any] | None = None,
    ) -> None:
        if image_index < 0:
            raise ValueError("image_index cannot be negative")
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO image_state(
                    fsn, image_index, normalized_url_hash, image_sha256, status,
                    ocr_fingerprint, ocr_detected, elapsed_ms, evidence_json,
                    updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(fsn, image_index) DO UPDATE SET
                    normalized_url_hash=excluded.normalized_url_hash,
                    image_sha256=excluded.image_sha256,
                    status=excluded.status,
                    ocr_fingerprint=excluded.ocr_fingerprint,
                    ocr_detected=excluded.ocr_detected,
                    elapsed_ms=excluded.elapsed_ms,
                    evidence_json=excluded.evidence_json,
                    updated_at=excluded.updated_at
                """,
                (
                    fsn,
                    image_index,
                    normalized_url_hash,
                    image_sha256,
                    status,
                    None if ocr_fingerprint is None else str(ocr_fingerprint),
                    None if ocr_detected is None else int(ocr_detected),
                    elapsed_ms,
                    _json_dump(evidence),
                    _timestamp(),
                ),
            )

    def list_image_states(self, fsn: str) -> tuple[ImageStateRecord, ...]:
        with self._lock:
            self._ensure_open()
            rows = self._connection.execute(
                "SELECT * FROM image_state WHERE fsn=? ORDER BY image_index",
                (fsn,),
            ).fetchall()
        return tuple(
            ImageStateRecord(
                fsn=row["fsn"],
                image_index=row["image_index"],
                normalized_url_hash=row["normalized_url_hash"],
                image_sha256=row["image_sha256"],
                status=row["status"],
                ocr_fingerprint=row["ocr_fingerprint"],
                ocr_detected=None if row["ocr_detected"] is None else bool(row["ocr_detected"]),
                elapsed_ms=row["elapsed_ms"],
                evidence=_json_load(row["evidence_json"]),
            )
            for row in rows
        )

    def put_ocr_cache(
        self,
        image_sha256: str,
        ocr_fingerprint: str,
        detected: bool,
        evidence: Mapping[str, Any],
        *,
        elapsed_ms: float | None = None,
    ) -> None:
        """Cache exact bytes only under the complete OCR configuration key."""

        image_key = image_sha256.strip().casefold()
        fingerprint = ocr_fingerprint.strip()
        if not image_key or not fingerprint:
            raise ValueError("image_sha256 and ocr_fingerprint are required")
        stamp = _timestamp()
        with self._transaction() as connection:
            connection.execute(
                """
                INSERT INTO ocr_cache(
                    image_sha256, ocr_fingerprint, detected, evidence_json,
                    elapsed_ms, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(image_sha256, ocr_fingerprint) DO UPDATE SET
                    detected=excluded.detected,
                    evidence_json=excluded.evidence_json,
                    elapsed_ms=excluded.elapsed_ms,
                    updated_at=excluded.updated_at
                """,
                (
                    image_key,
                    fingerprint,
                    int(detected),
                    _json_dump(evidence),
                    elapsed_ms,
                    stamp,
                    stamp,
                ),
            )

    store_cached_ocr = put_ocr_cache

    def import_ocr_cache(self, previous_checkpoint: str | Path) -> int:
        """Import only exact-byte OCR cache rows from a prior dated checkpoint.

        The source is opened in SQLite read-only/query-only mode and must have
        the exact supported schema. No source job, attempt, image-state, input,
        or FSN result table is attached or queried. Existing destination cache
        entries win via ``INSERT OR IGNORE``.
        """

        source_path = Path(previous_checkpoint).expanduser().resolve()
        if source_path == self.path:
            raise ValueError("Cannot import OCR cache from the active checkpoint")
        if not source_path.is_file():
            raise StateStoreError(f"Previous checkpoint does not exist: {source_path}")

        source: sqlite3.Connection | None = None
        try:
            source = sqlite3.connect(
                f"{source_path.as_uri()}?mode=ro",
                uri=True,
                isolation_level=None,
                check_same_thread=False,
            )
            source.row_factory = sqlite3.Row
            source.execute("PRAGMA query_only=ON")
            source.execute("PRAGMA trusted_schema=OFF")
            schema_row = source.execute(
                "SELECT value FROM metadata WHERE key='schema_version'"
            ).fetchone()
            try:
                source_schema = None if schema_row is None else int(schema_row[0])
            except (TypeError, ValueError) as exc:
                raise StateStoreError(
                    f"Previous checkpoint has an invalid schema version: {source_path}"
                ) from exc
            if source_schema != SCHEMA_VERSION:
                raise StateStoreError(
                    "Previous checkpoint schema is incompatible: "
                    f"{source_schema!r}; expected {SCHEMA_VERSION}"
                )
            expected_columns = (
                "image_sha256",
                "ocr_fingerprint",
                "detected",
                "evidence_json",
                "elapsed_ms",
                "created_at",
                "updated_at",
            )
            columns = tuple(
                str(row["name"])
                for row in source.execute("PRAGMA table_info(ocr_cache)").fetchall()
            )
            if columns != expected_columns:
                raise StateStoreError(
                    f"Previous checkpoint OCR cache schema is incompatible: {source_path}"
                )
            source_rows = source.execute(
                """
                SELECT image_sha256, ocr_fingerprint, detected, evidence_json,
                       elapsed_ms, created_at, updated_at
                FROM ocr_cache
                """
            ).fetchall()
        except sqlite3.Error as exc:
            raise StateStoreError(
                f"Could not read previous checkpoint OCR cache {source_path}: {exc}"
            ) from exc
        finally:
            if source is not None:
                source.close()

        imported_rows: list[tuple[object, ...]] = []
        for row in source_rows:
            image_key = str(row["image_sha256"]).strip().casefold()
            fingerprint = str(row["ocr_fingerprint"]).strip()
            if len(image_key) != 64 or any(
                character not in "0123456789abcdef" for character in image_key
            ):
                raise StateStoreError(
                    f"Previous checkpoint contains an invalid image SHA-256: {source_path}"
                )
            try:
                detected = int(row["detected"])
            except (TypeError, ValueError) as exc:
                raise StateStoreError(
                    f"Previous checkpoint contains invalid OCR cache data: {source_path}"
                ) from exc
            if not fingerprint or detected not in (0, 1):
                raise StateStoreError(
                    f"Previous checkpoint contains an invalid OCR cache key: {source_path}"
                )
            try:
                evidence = _json_dump(_json_load(str(row["evidence_json"])))
            except (json.JSONDecodeError, TypeError, ValueError) as exc:
                raise StateStoreError(
                    f"Previous checkpoint contains invalid OCR cache evidence: {source_path}"
                ) from exc
            imported_rows.append(
                (
                    image_key,
                    fingerprint,
                    detected,
                    evidence,
                    row["elapsed_ms"],
                    str(row["created_at"]),
                    str(row["updated_at"]),
                )
            )

        with self._transaction() as connection:
            before = connection.total_changes
            connection.executemany(
                """
                INSERT OR IGNORE INTO ocr_cache(
                    image_sha256, ocr_fingerprint, detected, evidence_json,
                    elapsed_ms, created_at, updated_at
                ) VALUES(?, ?, ?, ?, ?, ?, ?)
                """,
                imported_rows,
            )
            return connection.total_changes - before

    def get_ocr_cache(
        self,
        image_sha256: str,
        ocr_fingerprint: str,
    ) -> OcrCacheRecord | None:
        image_key = image_sha256.strip().casefold()
        fingerprint = ocr_fingerprint.strip()
        with self._lock:
            self._ensure_open()
            row = self._connection.execute(
                """
                SELECT * FROM ocr_cache
                WHERE image_sha256=? AND ocr_fingerprint=?
                """,
                (image_key, fingerprint),
            ).fetchone()
        if row is None:
            return None
        return OcrCacheRecord(
            image_sha256=row["image_sha256"],
            ocr_fingerprint=row["ocr_fingerprint"],
            detected=bool(row["detected"]),
            evidence=_json_load(row["evidence_json"]),
            elapsed_ms=row["elapsed_ms"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    get_cached_ocr = get_ocr_cache


__all__ = [
    "ALL_STATUSES",
    "DEFINITIVE_STATUSES",
    "ImageStateRecord",
    "InputFingerprintMismatch",
    "JobRecord",
    "OcrCacheRecord",
    "StateStore",
    "StateStoreError",
    "StateTransitionError",
]
