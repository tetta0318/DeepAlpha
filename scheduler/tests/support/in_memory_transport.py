"""`InMemoryTransport`: a scripted in-process App Server transport for tests (`feed_*` plays the server)."""

from __future__ import annotations

import json
import queue
import threading
import time
from typing import Any, Mapping

from allowance_scheduler.codex.appserver import DEFAULT_MAX_MESSAGE_BYTES, MessageTooLarge

_EOF_MARK = object()


class InMemoryTransport:
    """Fake transport for tests: `feed_*` plays the server, `sent` records client output."""

    def __init__(self, max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES) -> None:
        self._incoming: queue.Queue[Any] = queue.Queue()
        self.sent: list[dict[str, Any]] = []
        self.sent_raw: list[str] = []
        self._sent_cond = threading.Condition()
        self._max = max_message_bytes
        self.closed = False

    # server side
    def feed(self, message: Mapping[str, Any]) -> None:
        self._incoming.put(json.dumps(message))

    def feed_raw(self, line: str) -> None:
        self._incoming.put(line)

    def feed_eof(self) -> None:
        self._incoming.put(_EOF_MARK)

    def wait_sent(self, count: int, timeout: float = 2.0) -> list[dict[str, Any]]:
        deadline = time.monotonic() + timeout
        with self._sent_cond:
            while len(self.sent) < count:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"expected {count} sent messages, saw {len(self.sent)}")
                self._sent_cond.wait(remaining)
            return list(self.sent)

    # Transport
    def send_line(self, line: str) -> None:
        if self.closed:
            raise BrokenPipeError("closed")
        with self._sent_cond:
            self.sent_raw.append(line)
            self.sent.append(json.loads(line))
            self._sent_cond.notify_all()

    def read_line(self) -> str | None:
        item = self._incoming.get()
        if item is _EOF_MARK:
            return None
        if len(item.encode("utf-8")) > self._max:
            raise MessageTooLarge(f"line exceeds {self._max} bytes")
        return item

    def close(self) -> None:
        self.closed = True
        self._incoming.put(_EOF_MARK)
