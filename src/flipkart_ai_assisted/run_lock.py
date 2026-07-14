"""Cross-process checkpoint lock with conservative stale-owner recovery."""

from __future__ import annotations

import importlib
import json
import os
import socket
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4


class ProcessLockError(RuntimeError):
    """Another live process owns the checkpoint lock or the lock is invalid."""


def _process_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        # Unlike POSIX, os.kill(pid, 0) is not a harmless existence probe on
        # Windows. Query a process handle without delivering any signal.
        import ctypes
        from ctypes import wintypes

        process_query_limited_information = 0x1000
        still_active = 259
        error_invalid_parameter = 87
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        handle = kernel32.OpenProcess(process_query_limited_information, False, pid)
        if not handle:
            # Access denied means a process exists but cannot be queried. Only
            # INVALID_PARAMETER proves that the PID is absent.
            return ctypes.get_last_error() != error_invalid_parameter
        try:
            exit_code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True
            return exit_code.value == still_active
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class ProcessLock:
    """Own a sibling ``.lock`` file for the lifetime of a mutating command."""

    def __init__(self, checkpoint_path: str | Path) -> None:
        checkpoint = Path(checkpoint_path).expanduser().resolve()
        self.path = checkpoint.with_suffix(checkpoint.suffix + ".lock")
        self.guard_path = checkpoint.with_suffix(checkpoint.suffix + ".lock.guard")
        self.token = uuid4().hex
        self._owned = False
        self._guard_descriptor: int | None = None

    def __enter__(self) -> ProcessLock:
        self.acquire()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.release()

    def acquire(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._acquire_guard()
        payload = {
            "pid": os.getpid(),
            "host": socket.gethostname(),
            "token": self.token,
            "created_at": datetime.now(UTC).isoformat(),
        }
        encoded = json.dumps(payload, sort_keys=True).encode("utf-8")
        try:
            for attempt in range(2):
                try:
                    descriptor = os.open(
                        self.path,
                        os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                        0o600,
                    )
                except FileExistsError:
                    if attempt or not self._recover_stale_lock():
                        raise ProcessLockError(
                            f"Checkpoint is already locked: {self.path}"
                        ) from None
                    continue
                try:
                    os.write(descriptor, encoded)
                    os.fsync(descriptor)
                finally:
                    os.close(descriptor)
                self._owned = True
                return
            raise ProcessLockError(f"Could not acquire checkpoint lock: {self.path}")
        except BaseException:
            self._release_guard()
            raise

    def _acquire_guard(self) -> None:
        descriptor = os.open(self.guard_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            if os.fstat(descriptor).st_size == 0:
                os.write(descriptor, b"\0")
                os.fsync(descriptor)
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
            else:
                fcntl = importlib.import_module("fcntl")
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(descriptor)
            raise ProcessLockError(f"Checkpoint is already locked: {self.path}") from exc
        self._guard_descriptor = descriptor

    def _release_guard(self) -> None:
        descriptor = self._guard_descriptor
        if descriptor is None:
            return
        try:
            os.lseek(descriptor, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(descriptor, msvcrt.LK_UNLCK, 1)
            else:
                fcntl = importlib.import_module("fcntl")
                fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)
            self._guard_descriptor = None

    def _recover_stale_lock(self) -> bool:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            pid = int(raw["pid"])
            host = str(raw["host"])
        except (OSError, ValueError, KeyError, TypeError, json.JSONDecodeError):
            # A malformed lock might still belong to a live writer.  Requiring
            # manual review is safer than deleting ownership evidence blindly.
            return False
        if host != socket.gethostname() or _process_is_alive(pid):
            return False
        try:
            self.path.unlink()
        except OSError:
            return False
        return True

    def release(self) -> None:
        if not self._owned:
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if raw.get("token") == self.token:
                self.path.unlink(missing_ok=True)
        except (OSError, json.JSONDecodeError):
            # Never remove a file whose ownership can no longer be proven.
            pass
        finally:
            self._owned = False
            self._release_guard()
