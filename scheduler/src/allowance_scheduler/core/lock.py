"""OS-backed exclusive worker lock (fcntl.flock) keyed by the database's canonical path.
Public: ExclusiveLock. Imports only core, interfaces and epoch.
"""

from __future__ import annotations

import fcntl
import os


class LockHeldError(Exception):
    """Another worker already holds the lock for this database."""


class ExclusiveLock:
    def __init__(self, db_path: str | os.PathLike) -> None:
        self.lock_path = os.path.realpath(os.fspath(db_path)) + ".lock"
        self._fd: int | None = None

    def acquire(self) -> "ExclusiveLock":
        if self._fd is not None:
            return self
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            raise LockHeldError(f"worker lock is held: {self.lock_path}") from exc
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
        self._fd = fd
        return self

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None

    @property
    def held(self) -> bool:
        return self._fd is not None

    def __enter__(self) -> "ExclusiveLock":
        return self.acquire()

    def __exit__(self, *exc: object) -> None:
        self.release()
