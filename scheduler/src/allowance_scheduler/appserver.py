"""Minimal JSON-RPC client for `codex app-server` over newline-delimited stdio.

Framing (verified against the codex-cli 0.163.0 schema): one JSON object per
line. The wire format omits the `"jsonrpc"` member; this client never sends it
and ignores it on receipt. A message with `id` and `method` is a request, `id`
with `result`/`error` is a response, and `method` alone is a notification.
Handshake: `initialize` request (`clientInfo` required), then an `initialized`
notification.

Design points:
- `Transport` is a tiny abstraction so tests use an in-memory fake.
- A single background reader thread dispatches responses by id, queues
  notifications, and hands server-initiated requests to a responder thread that
  answers them through an optional pluggable handler (default: decline), so the reader
  never blocks on a write.
- stdout is the protocol; stderr is drained into a bounded buffer and is never
  parsed as protocol.
- Oversized lines are fatal (framing is lost); malformed lines are counted and
  skipped.
"""

from __future__ import annotations

import itertools
import json
import queue
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, Sequence

DEFAULT_MAX_MESSAGE_BYTES = 4 * 1024 * 1024
DEFAULT_STDERR_LIMIT = 64 * 1024
DEFAULT_NOTIFICATION_QUEUE = 1024
METHOD_NOT_FOUND = -32601

_EOF = object()


class AppServerError(Exception):
    """Base class for client errors."""


class TransportClosed(AppServerError):
    """The connection ended or the client was closed."""


class SendFailed(TransportClosed):
    """The request was definitely not written (closed client, write error, or size bound).

    A plain `TransportClosed` from `request()` means the write may have happened and the
    connection ended before a response arrived.
    """


class RpcTimeout(AppServerError):
    """No response arrived within the request timeout."""


class MessageTooLarge(AppServerError):
    """An incoming line exceeded the configured bound."""


class RpcError(AppServerError):
    """The server answered with a JSON-RPC error object."""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(f"JSON-RPC error {code}: {message}")
        self.code = code
        self.message = message
        self.data = data


class Transport(Protocol):
    def send_line(self, line: str) -> None:
        """Write one complete message (no trailing newline) or raise OSError."""

    def read_line(self) -> str | None:
        """Block for the next line. None on EOF. Raise MessageTooLarge if over bound."""

    def close(self) -> None: ...


class SubprocessTransport:
    """Runs an explicitly configured command; stdout is protocol, stderr is isolated."""

    def __init__(
        self,
        command: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
        cwd: str | None = None,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        stderr_limit: int = DEFAULT_STDERR_LIMIT,
    ) -> None:
        if not command:
            raise ValueError("command must be explicit and non-empty")
        self._max = max_message_bytes
        self._stderr_limit = stderr_limit
        self._stderr = bytearray()  # bounded: keeps only the newest stderr_limit bytes
        self._stderr_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._proc = subprocess.Popen(
            list(command),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=None if env is None else dict(env),
            cwd=cwd,
        )
        self._stderr_thread = threading.Thread(target=self._drain_stderr, name="appserver-stderr", daemon=True)
        self._stderr_thread.start()

    def _drain_stderr(self) -> None:
        stream = self._proc.stderr
        assert stream is not None
        while True:
            chunk = stream.read1(4096)  # type: ignore[attr-defined]
            if not chunk:
                return
            with self._stderr_lock:
                self._stderr.extend(chunk)
                if len(self._stderr) > self._stderr_limit:
                    del self._stderr[: len(self._stderr) - self._stderr_limit]

    def stderr_tail(self) -> str:
        with self._stderr_lock:
            return bytes(self._stderr).decode("utf-8", "replace")

    def send_line(self, line: str) -> None:
        data = line.encode("utf-8") + b"\n"
        with self._write_lock:
            stdin = self._proc.stdin
            if stdin is None or stdin.closed:
                raise BrokenPipeError("stdin closed")
            stdin.write(data)
            stdin.flush()

    def read_line(self) -> str | None:
        stdout = self._proc.stdout
        assert stdout is not None
        raw = stdout.readline(self._max + 2)
        if not raw:
            return None
        if len(raw) > self._max + 1 and not raw.endswith(b"\n"):
            raise MessageTooLarge(f"line exceeds {self._max} bytes")
        return raw.decode("utf-8", "replace").rstrip("\r\n")

    def close(self) -> None:
        proc = self._proc
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream is not None:
                    stream.close()
            except OSError:
                pass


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
        self._incoming.put(_EOF)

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
        if item is _EOF:
            return None
        if len(item.encode("utf-8")) > self._max:
            raise MessageTooLarge(f"line exceeds {self._max} bytes")
        return item

    def close(self) -> None:
        self.closed = True
        self._incoming.put(_EOF)


@dataclass(frozen=True)
class Notification:
    method: str
    params: Any = None


# A server-request handler maps (method, params) to a JSON-RPC `result` object, or returns None
# to decline with the default error. It runs on the responder thread, never on the reader.
ServerRequestHandler = Callable[[str, Any], "Mapping[str, Any] | None"]


class _Pending:
    __slots__ = ("event", "response")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.response: dict[str, Any] | None = None


class AppServerClient:
    def __init__(
        self,
        transport: Transport,
        *,
        max_message_bytes: int = DEFAULT_MAX_MESSAGE_BYTES,
        notification_queue_size: int = DEFAULT_NOTIFICATION_QUEUE,
        server_request_handler: ServerRequestHandler | None = None,
    ) -> None:
        self._transport = transport
        self._server_request_handler = server_request_handler
        self._max = max_message_bytes
        self._ids = itertools.count(1)
        self._pending: dict[Any, _Pending] = {}
        self._lock = threading.Lock()
        self._notifications: queue.Queue[Notification | object] = queue.Queue(maxsize=notification_queue_size)
        self._subscribers: list[Callable[[Notification], None]] = []
        self._responder_queue: queue.Queue[Any] = queue.Queue()
        self._closed = threading.Event()
        self._fatal: Exception | None = None
        self.malformed_lines = 0
        self.dropped_notifications = 0
        self.unmatched_responses = 0
        self.declined_requests: list[str] = []  # method names only
        self.handled_requests: list[str] = []  # method names answered by the handler
        self._reader = threading.Thread(target=self._read_loop, name="appserver-reader", daemon=True)
        self._responder = threading.Thread(target=self._respond_loop, name="appserver-responder", daemon=True)
        self._reader.start()
        self._responder.start()

    # ----------------------------------------------------------- public API

    def request(self, method: str, params: Any = None, timeout: float = 10.0) -> Any:
        """Send a request and return its `result`. Raises RpcError, RpcTimeout, TransportClosed."""
        if self._closed.is_set():
            raise SendFailed(str(self._fatal) if self._fatal else "client closed")
        request_id = next(self._ids)
        pending = _Pending()
        with self._lock:
            self._pending[request_id] = pending
        message: dict[str, Any] = {"id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        try:
            self._send(message)
        except OSError as exc:
            self._forget(request_id)
            raise SendFailed(f"send failed: {type(exc).__name__}") from exc
        if not pending.event.wait(timeout):
            self._forget(request_id)
            if pending.response is None:  # re-check: a response may have raced the timeout
                raise RpcTimeout(f"{method} timed out after {timeout}s")
        response = pending.response
        if response is None:
            raise TransportClosed(str(self._fatal) if self._fatal else "connection closed")
        if "error" in response:
            err = response["error"] if isinstance(response["error"], dict) else {}
            code = err.get("code")
            raise RpcError(code if isinstance(code, int) else -32603, str(err.get("message", "")), err.get("data"))
        return response.get("result")

    def notify(self, method: str, params: Any = None) -> None:
        message: dict[str, Any] = {"method": method}
        if params is not None:
            message["params"] = params
        try:
            self._send(message)
        except OSError as exc:
            raise TransportClosed(f"send failed: {type(exc).__name__}") from exc

    def initialize(
        self,
        client_name: str,
        client_version: str,
        timeout: float = 15.0,
        capabilities: Mapping[str, Any] | None = None,
    ) -> Any:
        """Handshake: `initialize` request, then the `initialized` notification."""
        params: dict[str, Any] = {"clientInfo": {"name": client_name, "version": client_version}}
        if capabilities is not None:
            params["capabilities"] = dict(capabilities)
        result = self.request("initialize", params, timeout)
        self.notify("initialized")
        return result

    def notifications(self, timeout: float | None = None) -> Notification | None:
        """Next queued notification, or None on timeout / after close with nothing queued."""
        try:
            item = self._notifications.get(timeout=timeout)
        except queue.Empty:
            return None
        if item is _EOF:
            self._notifications.put(_EOF)  # keep waking other consumers
            return None
        return item  # type: ignore[return-value]

    def set_server_request_handler(self, handler: ServerRequestHandler | None) -> None:
        """Install (or remove) the policy that answers server-initiated requests. Default: decline."""
        self._server_request_handler = handler

    def subscribe(self, callback: Callable[[Notification], None]) -> None:
        """Also deliver notifications to `callback` on the reader thread (must not block)."""
        self._subscribers.append(callback)

    @property
    def closed(self) -> bool:
        return self._closed.is_set()

    def close(self) -> None:
        self._shutdown(None)
        try:
            self._transport.close()
        finally:
            self._reader.join(timeout=3)
            self._responder.join(timeout=3)

    # -------------------------------------------------------------- internals

    def _send(self, message: Mapping[str, Any]) -> None:
        line = json.dumps(message, separators=(",", ":"))
        if len(line.encode("utf-8")) > self._max:
            raise OSError("outgoing message exceeds size bound")
        self._transport.send_line(line)

    def _forget(self, request_id: Any) -> None:
        with self._lock:
            self._pending.pop(request_id, None)

    def _shutdown(self, error: Exception | None) -> None:
        with self._lock:
            if error is not None and self._fatal is None:
                self._fatal = error
            self._closed.set()
            pending = list(self._pending.values())
            self._pending.clear()
        for item in pending:
            item.event.set()  # response stays None -> TransportClosed
        try:
            self._notifications.put_nowait(_EOF)
        except queue.Full:
            pass
        self._responder_queue.put(_EOF)

    def _read_loop(self) -> None:
        try:
            while True:
                line = self._transport.read_line()
                if line is None:
                    self._shutdown(TransportClosed("connection closed by server"))
                    return
                if len(line.encode("utf-8")) > self._max:
                    raise MessageTooLarge(f"line exceeds {self._max} bytes")
                if not line.strip():
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    self.malformed_lines += 1
                    continue
                if not isinstance(message, dict):
                    self.malformed_lines += 1
                    continue
                self._dispatch(message)
        except Exception as exc:  # noqa: BLE001 - reader must record any fatal error
            self._shutdown(exc if isinstance(exc, AppServerError) else TransportClosed(type(exc).__name__))

    def _dispatch(self, message: dict[str, Any]) -> None:
        has_id = "id" in message
        if has_id and "method" in message:
            self._responder_queue.put(message)
        elif has_id and ("result" in message or "error" in message):
            with self._lock:
                pending = self._pending.pop(message["id"], None)
            if pending is None:
                self.unmatched_responses += 1
                return
            pending.response = message
            pending.event.set()
        elif "method" in message and isinstance(message["method"], str):
            note = Notification(message["method"], message.get("params"))
            try:
                self._notifications.put_nowait(note)
            except queue.Full:
                self.dropped_notifications += 1
            for callback in list(self._subscribers):
                try:
                    callback(note)
                except Exception:  # noqa: BLE001 - subscriber bugs must not kill the reader
                    pass
        else:
            self.malformed_lines += 1

    def _respond_loop(self) -> None:
        while True:
            item = self._responder_queue.get()
            if item is _EOF:
                return
            method = str(item.get("method"))
            result: Mapping[str, Any] | None = None
            handler = self._server_request_handler
            if handler is not None:
                try:
                    result = handler(method, item.get("params"))
                except Exception:  # noqa: BLE001 - a broken policy must fail closed (decline)
                    result = None
            if result is not None:
                self.handled_requests.append(method)
                reply: dict[str, Any] = {"id": item["id"], "result": dict(result)}
            else:
                self.declined_requests.append(method)
                reply = {
                    "id": item["id"],
                    "error": {"code": METHOD_NOT_FOUND, "message": "client does not handle server requests"},
                }
            try:
                self._send(reply)
            except OSError:
                pass
