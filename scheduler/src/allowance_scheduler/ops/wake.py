"""Phase 4: portable wake-up of a sleeping `scheduler run` (a touch file in the state directory).

`wake()` atomically replaces `<state_dir>/wake` with a fresh token; the worker loop notices a change
of the file's identity (inode, mtime, size) while it sleeps and re-evaluates immediately. Plain
polling of one small file works on every POSIX local filesystem, needs no extra process and is
safe if a wake is lost: the worker re-evaluates at the decision's `next_check_at` anyway.
Public: wake, Waiter. Imports only the stdlib.
"""

from __future__ import annotations

import os
import threading
import time
from typing import Callable

POLL_S = 0.1


def _signature(path: str) -> tuple[int, int, int] | None:
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    return (st.st_ino, st.st_mtime_ns, st.st_size)


def wake(path: str) -> None:
    """Signal a running worker. Safe to call when no worker is running."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = f"{path}.tmp-{os.getpid()}-{time.time_ns()}"
    with open(tmp, "w", encoding="ascii") as fh:
        fh.write(f"{time.time_ns()}-{os.getpid()}\n")
    os.replace(tmp, path)


class Waiter:
    """Sleep up to a timeout, returning early on a wake or when `stop` is set."""

    def __init__(self, path: str, stop: threading.Event | None = None, *, poll_s: float = POLL_S,
                 sleep: Callable[[float], None] = time.sleep, monotonic: Callable[[], float] = time.monotonic) -> None:
        self.path, self.stop, self.poll_s = path, stop or threading.Event(), poll_s
        self._sleep, self._mono = sleep, monotonic
        self._seen = _signature(path)

    def mark_seen(self) -> None:
        """Treat everything up to now as handled (call before evaluating, so a later wake is not lost)."""
        self._seen = _signature(self.path)

    def woken(self) -> bool:
        return _signature(self.path) != self._seen

    def wait(self, timeout_s: float) -> tuple[str, float]:
        """Returns (reason, elapsed_real_s) with reason in `timeout`, `wake`, `stop`."""
        start = self._mono()
        while True:
            if self.stop.is_set():
                return "stop", self._mono() - start
            if self.woken():
                return "wake", self._mono() - start
            left = timeout_s - (self._mono() - start)
            if left <= 0:
                return "timeout", self._mono() - start
            self._sleep(min(self.poll_s, left))
