"""One `k4cm-server run` per data directory, enforced by an OS file lock.

A second copy is not harmless even though it cannot bind the API port: uvicorn
runs the app's startup (relay listeners, monitor, audit rows) *before* it
binds, so a duplicate launched by hand or by the watchdog would fail on the
relay ports, write misleading `relay.failed` rows and briefly run a second
monitor against the same database, then die on the API port. Taking the lock
first makes the second copy stop before it touches anything.

The lock is the OS's (`fcntl.flock` / `msvcrt.locking`), so it vanishes with
the process however it ends, and a stale lock file from a crash never blocks
a restart. The file's contents are only informational.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import BinaryIO

LOCK_NAME = "k4cm-server.lock"


class AlreadyRunning(Exception):
    """Another process holds the data directory's lock."""


class InstanceLock:
    def __init__(self, data_dir: Path):
        self.path = Path(data_dir) / LOCK_NAME
        self._file: BinaryIO | None = None

    def acquire(self) -> InstanceLock:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(self.path, "a+b")  # noqa: SIM115 - held for the process lifetime
        try:
            _lock(handle)
        except OSError:
            handle.close()
            raise AlreadyRunning(str(self.path)) from None
        handle.seek(0)
        handle.truncate()
        handle.write(f"{os.getpid()}\n".encode())
        handle.flush()
        self._file = handle
        return self

    def release(self) -> None:
        if self._file is not None:
            try:
                _unlock(self._file)
            finally:
                self._file.close()
                self._file = None


if sys.platform == "win32":
    import msvcrt

    # Lock one byte far past any content, so writing the pid is not blocked.
    _OFFSET = 1 << 20

    def _lock(handle: BinaryIO) -> None:
        handle.seek(_OFFSET)
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock(handle: BinaryIO) -> None:
        handle.seek(_OFFSET)
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _lock(handle: BinaryIO) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(handle: BinaryIO) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
