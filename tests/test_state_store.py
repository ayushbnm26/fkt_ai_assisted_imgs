from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from flipkart_ai_assisted.models import ErrorCode, InputDataset, InputRow, JobStatus
from flipkart_ai_assisted.state_store import (
    InputFingerprintMismatch,
    StateStore,
    StateTransitionError,
)


def _dataset(path: Path, digest: str = "a" * 64) -> InputDataset:
    return InputDataset(
        path=path,
        workbook_sha256=digest,
        sheet_name="Sheet",
        headers=("FSN",),
        rows=(
            InputRow(2, "first", "FIRST"),
            InputRow(3, " FIRST ", "FIRST"),
            InputRow(4, "second", "SECOND"),
        ),
        unique_fsns=("FIRST", "SECOND"),
        duplicate_count=1,
        empty_count=0,
        invalid_count=0,
    )


def test_wal_full_durability_and_per_fsn_completion_survive_restart(
    tmp_path: Path,
) -> None:
    database = tmp_path / "checkpoint.db"
    dataset = _dataset(tmp_path / "input.xlsx")
    with StateStore(database) as store:
        assert str(store.pragma_value("journal_mode")).casefold() == "wal"
        assert store.pragma_value("synchronous") == 2
        store.bind_input(dataset, run_configuration_fingerprint="config-v1")
        claimed = store.claim_job("FIRST")
        assert claimed is not None and claimed.attempts == 1
        result = store.complete_job("FIRST", JobStatus.YES, evidence={"image": 0})
        assert result.result == "Yes"

        # A separate reader sees the committed FSN before the writer closes.
        reader = sqlite3.connect(database)
        assert reader.execute("SELECT status FROM jobs WHERE fsn='FIRST'").fetchone()[0] == "YES"
        reader.close()

    with StateStore(database) as resumed:
        resumed.bind_input(dataset, run_configuration_fingerprint="config-v1")
        assert resumed.claim_job("FIRST") is None
        persisted = resumed.get_job("FIRST")
        assert persisted is not None
        assert persisted.status == JobStatus.YES
        assert persisted.attempts == 1
        with pytest.raises(StateTransitionError):
            resumed.complete_job("FIRST", JobStatus.NO)


def test_unbound_probe_jobs_cannot_contaminate_a_workbook_manifest(tmp_path: Path) -> None:
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.seed_jobs(["FIRST"])
        store.complete_job("FIRST", JobStatus.YES)
        with pytest.raises(InputFingerprintMismatch, match="unbound probe jobs"):
            store.bind_input(_dataset(tmp_path / "input.xlsx"))


def test_stale_in_progress_is_recovered_and_retried_with_new_attempt(
    tmp_path: Path,
) -> None:
    database = tmp_path / "checkpoint.db"
    start = datetime(2026, 7, 13, tzinfo=UTC)
    with StateStore(database) as store:
        store.seed_jobs(["FIRST"])
        assert store.claim_job("FIRST", now=start) is not None
        assert store.reclaim_stale_in_progress(60, now=start + timedelta(seconds=59)) == ()
        assert store.reclaim_stale_in_progress(60, now=start + timedelta(seconds=61)) == ("FIRST",)
        recovered = store.get_job("FIRST")
        assert recovered is not None
        assert recovered.status == JobStatus.RETRYABLE_ERROR
        assert recovered.error_code == "UNEXPECTED_ERROR"
        assert recovered.attempts == 1

        second = store.claim_job("FIRST", now=start + timedelta(seconds=62))
        assert second is not None and second.attempts == 2


def test_structured_failure_and_attempt_are_persisted(tmp_path: Path) -> None:
    database = tmp_path / "checkpoint.db"
    with StateStore(database) as store:
        store.seed_jobs(["FIRST"])
        store.claim_job("FIRST")
        failed = store.fail_job(
            "FIRST",
            JobStatus.RETRYABLE_ERROR,
            ErrorCode.PAGE_TIMEOUT,
            "page timed out\nwithout identity",
            stage="page",
        )
        assert failed.status == JobStatus.RETRYABLE_ERROR
        assert failed.error_code == "PAGE_TIMEOUT"
        assert failed.error_message == "page timed out without identity"
        assert failed.retryable is True
        assert failed.attempts == 1


def test_exception_mid_completion_rolls_back_the_entire_fsn_transaction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "checkpoint.db"
    with StateStore(database) as store:
        store.seed_jobs(["FIRST"])

        def interrupt_after_write(
            instance: StateStore,
            connection: sqlite3.Connection,
            row: sqlite3.Row,
            stamp: str,
        ) -> int:
            connection.execute(
                "UPDATE jobs SET attempts=99, status='IN_PROGRESS' WHERE fsn=?",
                (row["fsn"],),
            )
            raise RuntimeError("injected checkpoint interruption")

        monkeypatch.setattr(StateStore, "_ensure_attempt", interrupt_after_write)
        with pytest.raises(RuntimeError, match="injected checkpoint"):
            store.complete_job("FIRST", JobStatus.YES)

        unchanged = store.get_job("FIRST")
        assert unchanged is not None
        assert unchanged.status == JobStatus.PENDING
        assert unchanged.attempts == 0


def test_changed_input_or_material_config_is_rejected(tmp_path: Path) -> None:
    database = tmp_path / "checkpoint.db"
    with StateStore(database) as store:
        store.bind_input(_dataset(tmp_path / "a.xlsx"), run_configuration_fingerprint="a")
        with pytest.raises(InputFingerprintMismatch):
            store.bind_input(
                _dataset(tmp_path / "b.xlsx", "b" * 64),
                run_configuration_fingerprint="a",
            )
        with pytest.raises(InputFingerprintMismatch):
            store.bind_input(
                _dataset(tmp_path / "a.xlsx"),
                run_configuration_fingerprint="changed",
            )


def test_ocr_cache_is_exactly_keyed_by_bytes_and_configuration(tmp_path: Path) -> None:
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.put_ocr_cache(
            "ABCD",
            "ocr-v1",
            True,
            {"normalized_text": "aiassisted"},
            elapsed_ms=12.5,
        )
        hit = store.get_ocr_cache("abcd", "ocr-v1")
        assert hit is not None
        assert hit.detected is True
        assert hit.evidence["normalized_text"] == "aiassisted"
        assert hit.elapsed_ms == 12.5
        assert store.get_ocr_cache("abcd", "ocr-v2") is None
        assert store.get_ocr_cache("different", "ocr-v1") is None


def test_image_progress_is_upserted_for_in_fsn_resume(tmp_path: Path) -> None:
    with StateStore(tmp_path / "checkpoint.db") as store:
        store.seed_jobs(["FIRST"])
        store.save_image_state(
            "FIRST",
            0,
            "OCR_COMPLETE",
            normalized_url_hash="urlhash",
            image_sha256="imagehash",
            ocr_fingerprint="v1",
            ocr_detected=False,
            evidence={"text": ""},
        )
        rows = store.list_image_states("FIRST")
        assert len(rows) == 1
        assert rows[0].image_sha256 == "imagehash"
        assert rows[0].ocr_detected is False
