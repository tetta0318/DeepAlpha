import json
import sys
import threading
import time

import pytest

from support.in_memory_transport import InMemoryTransport
from allowance_scheduler.codex.appserver import (
    AppServerClient,
    MessageTooLarge,
    RpcError,
    RpcTimeout,
    SubprocessTransport,
    TransportClosed,
)


@pytest.fixture
def pair():
    transport = InMemoryTransport()
    client = AppServerClient(transport)
    yield transport, client
    client.close()


def call_in_thread(client, *args, **kwargs):
    fn = kwargs.pop('fn', client.request)
    box = {}

    def run():
        try:
            box["result"] = fn(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            box["error"] = exc

    thread = threading.Thread(target=run)
    thread.start()
    return thread, box


def test_handshake_initialize_then_initialized(pair):
    transport, client = pair
    thread, box = call_in_thread(client, "initialize", {"clientInfo": {"name": "t", "version": "1"}}, 2)
    sent = transport.wait_sent(1)
    assert "jsonrpc" not in sent[0]
    transport.feed({"id": sent[0]["id"], "result": {"userAgent": "x"}})
    thread.join()
    assert box["result"] == {"userAgent": "x"}

    t2, box2 = call_in_thread(client, "probe", "0.1", 2, fn=client.initialize)
    sent = transport.wait_sent(2)
    assert sent[1]["method"] == "initialize"
    assert sent[1]["params"]["clientInfo"] == {"name": "probe", "version": "0.1"}
    transport.feed({"id": sent[1]["id"], "result": {}})
    t2.join()
    sent = transport.wait_sent(3)
    assert sent[2] == {"method": "initialized"}


def test_unique_ids_and_out_of_order_responses(pair):
    transport, client = pair
    t1, b1 = call_in_thread(client, "a", None, 2)
    t2, b2 = call_in_thread(client, "b", None, 2)
    sent = transport.wait_sent(2)
    ids = [m["id"] for m in sent]
    assert len(set(ids)) == 2
    by_method = {m["method"]: m["id"] for m in sent}
    transport.feed({"id": by_method["b"], "result": "B"})
    transport.feed({"id": by_method["a"], "result": "A"})
    t1.join()
    t2.join()
    assert b1["result"] == "A" and b2["result"] == "B"


def test_notification_before_response_is_queued(pair):
    transport, client = pair
    thread, box = call_in_thread(client, "m", None, 2)
    sent = transport.wait_sent(1)
    transport.feed({"method": "thread/started", "params": {"x": 1}})
    transport.feed({"id": sent[0]["id"], "result": 7})
    thread.join()
    assert box["result"] == 7
    note = client.notifications(timeout=1)
    assert note.method == "thread/started" and note.params == {"x": 1}
    assert client.notifications(timeout=0.05) is None


def test_subscribe_receives_notifications(pair):
    transport, client = pair
    seen = []
    client.subscribe(seen.append)
    transport.feed({"method": "n"})
    assert client.notifications(timeout=1).method == "n"
    assert [n.method for n in seen] == ["n"]


def test_server_request_declined_without_blocking_reader(pair):
    transport, client = pair
    thread, box = call_in_thread(client, "m", None, 2)
    sent = transport.wait_sent(1)
    transport.feed({"id": "srv-1", "method": "item/commandExecution/requestApproval", "params": {}})
    transport.feed({"id": sent[0]["id"], "result": "ok"})
    thread.join()
    assert box["result"] == "ok"
    replies = [m for m in transport.wait_sent(2) if m.get("id") == "srv-1"]
    assert replies and replies[0]["error"]["code"] == -32601
    assert client.declined_requests == ["item/commandExecution/requestApproval"]


def test_error_response_raises_rpc_error(pair):
    transport, client = pair
    thread, box = call_in_thread(client, "m", None, 2)
    sent = transport.wait_sent(1)
    transport.feed({"id": sent[0]["id"], "error": {"code": -32000, "message": "bad", "data": {"a": 1}}})
    thread.join()
    err = box["error"]
    assert isinstance(err, RpcError) and err.code == -32000 and err.data == {"a": 1}


def test_timeout_and_late_response_ignored(pair):
    transport, client = pair
    with pytest.raises(RpcTimeout):
        client.request("slow", None, timeout=0.05)
    sent = transport.wait_sent(1)
    transport.feed({"id": sent[0]["id"], "result": "late"})
    deadline = time.monotonic() + 1
    while client.unmatched_responses == 0 and time.monotonic() < deadline:
        time.sleep(0.01)
    assert client.unmatched_responses == 1
    # client still usable
    thread, box = call_in_thread(client, "again", None, 2)
    sent = transport.wait_sent(2)
    transport.feed({"id": sent[1]["id"], "result": 1})
    thread.join()
    assert box["result"] == 1


def test_malformed_line_is_skipped(pair):
    transport, client = pair
    thread, box = call_in_thread(client, "m", None, 2)
    sent = transport.wait_sent(1)
    transport.feed_raw("not json {")
    transport.feed_raw("[1,2]")
    transport.feed({"id": sent[0]["id"], "result": "fine"})
    thread.join()
    assert box["result"] == "fine"
    assert client.malformed_lines == 2


def test_oversized_message_is_fatal_and_fails_pending():
    transport = InMemoryTransport(max_message_bytes=10_000)
    client = AppServerClient(transport, max_message_bytes=200)
    try:
        thread, box = call_in_thread(client, "m", None, 2)
        transport.wait_sent(1)
        transport.feed_raw(json.dumps({"method": "big", "params": "x" * 500}))
        thread.join()
        assert isinstance(box["error"], TransportClosed)
        with pytest.raises(TransportClosed):
            client.request("again", None, 0.1)
    finally:
        client.close()


def test_oversized_outgoing_request_rejected(pair):
    transport, _ = pair
    client = AppServerClient(transport, max_message_bytes=100, close_timeout_s=0.1)  # a second reader shares the queue
    with pytest.raises(TransportClosed):
        client.request("m", {"x": "y" * 500}, 0.1)
    client.close()


def test_eof_fails_pending_requests(pair):
    transport, client = pair
    thread, box = call_in_thread(client, "m", None, 5)
    transport.wait_sent(1)
    transport.feed_eof()
    thread.join(timeout=2)
    assert isinstance(box["error"], TransportClosed)


def test_close_is_clean_and_idempotent():
    transport = InMemoryTransport()
    client = AppServerClient(transport)
    thread, box = call_in_thread(client, "m", None, 5)
    transport.wait_sent(1)
    client.close()
    thread.join(timeout=2)
    assert isinstance(box["error"], TransportClosed)
    client.close()
    assert client.closed and transport.closed
    with pytest.raises(TransportClosed):
        client.request("x", None, 0.1)
    assert client.notifications(timeout=0.05) is None


ECHO_SERVER = r"""
import sys, json
sys.stderr.write("noise " * 5000 + "\n")
sys.stderr.flush()
for line in sys.stdin:
    msg = json.loads(line)
    if "id" in msg:
        print(json.dumps({"id": msg["id"], "result": {"echo": msg["method"]}}), flush=True)
"""


def test_subprocess_transport_isolates_stderr_and_bounds_it():
    transport = SubprocessTransport([sys.executable, "-c", ECHO_SERVER], stderr_limit=1000)
    client = AppServerClient(transport)
    try:
        assert client.request("hello", None, timeout=10) == {"echo": "hello"}
        deadline = time.monotonic() + 5
        while len(transport.stderr_tail()) < 100 and time.monotonic() < deadline:
            time.sleep(0.02)
        tail = transport.stderr_tail()
        assert "noise" in tail and len(tail.encode()) <= 1000
        assert client.malformed_lines == 0
    finally:
        client.close()


def test_subprocess_oversized_line_is_fatal():
    code = "import sys\nsys.stdout.write('x'*5000+'\\n'); sys.stdout.flush()\nsys.stdin.read()\n"
    transport = SubprocessTransport([sys.executable, "-c", code], max_message_bytes=1000)
    client = AppServerClient(transport, max_message_bytes=1000)
    try:
        with pytest.raises(TransportClosed):
            client.request("m", None, timeout=5)
    finally:
        client.close()


def test_subprocess_requires_explicit_command():
    with pytest.raises(ValueError):
        SubprocessTransport([])
