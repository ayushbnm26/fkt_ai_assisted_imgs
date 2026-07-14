from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
from pathlib import Path

import pytest

from flipkart_ai_assisted.run_lock import (
    ProcessLock,
    ProcessLockError,
    _process_is_alive,
)


def test_second_owner_cannot_enter_and_release_preserves_new_owner(tmp_path: Path) -> None:
    checkpoint = tmp_path / "checkpoint.db"
    first = ProcessLock(checkpoint)
    second = ProcessLock(checkpoint)
    first.acquire()
    try:
        with pytest.raises(ProcessLockError, match="already locked"):
            second.acquire()
        assert first.path.exists()
    finally:
        first.release()
    assert not first.path.exists()


def test_stale_metadata_is_recovered_while_os_guard_is_held(tmp_path: Path) -> None:
    checkpoint = tmp_path / "checkpoint.db"
    lock = ProcessLock(checkpoint)
    lock.path.parent.mkdir(parents=True, exist_ok=True)
    lock.path.write_text(
        json.dumps({"pid": 2_147_483_647, "host": socket.gethostname()}),
        encoding="utf-8",
    )
    with lock:
        assert lock.path.exists()
    assert not lock.path.exists()


@pytest.mark.skipif(os.name != "nt", reason="Windows non-signaling PID regression")
def test_windows_liveness_probe_does_not_signal_live_child() -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    try:
        assert _process_is_alive(child.pid)
        assert child.poll() is None
    finally:
        child.terminate()
        child.wait(timeout=10)
