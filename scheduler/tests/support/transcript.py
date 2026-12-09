"""Replays recorded (synthetic) App Server transcripts through `InMemoryTransport`.

Step kinds (see tests/fixtures/codex/transcripts/*.json):
  {"expect": method, "reply": [msg, ...]}      wait for the next client message, check its method, feed the replies
  {"feed": [msg, ...]}                         feed messages immediately
  {"eof": true}                                server disconnect
  {"expect_response_to": id, ...}              the client's answer to a server-initiated request
Placeholders: "$id" -> the client request id, "$workspace" -> the workspace path, {"$fixture": name} -> the
`response` of tests/fixtures/codex/<name>.json.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "codex"
TRANSCRIPTS = FIX / "transcripts"


def load_transcript(name: str) -> dict[str, Any]:
    doc = json.loads((TRANSCRIPTS / f"{name}.json").read_text())
    assert doc["_synthetic"] is True and "SYNTHETIC" in doc["_note"]
    return doc


def _subst(value: Any, ctx: dict[str, Any]) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$fixture"}:
            return json.loads((FIX / f"{value['$fixture']}.json").read_text())["response"]
        return {k: _subst(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [_subst(v, ctx) for v in value]
    if value == "$id":
        return ctx["id"]
    if isinstance(value, str) and "$workspace" in value:
        return value.replace("$workspace", ctx["workspace"])
    return value


class TranscriptPlayer:
    def __init__(self, transport, name: str, workspace: str = "/work", *, wait_s: float = 5.0) -> None:
        self.transport, self.workspace, self.wait_s = transport, workspace, wait_s
        self.steps = load_transcript(name)["steps"]
        self.errors: list[str] = []
        self.finished = threading.Event()
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _next_sent(self, index: int) -> dict[str, Any] | None:
        deadline = time.monotonic() + self.wait_s
        while time.monotonic() < deadline:
            if len(self.transport.sent) > index:
                return self.transport.sent[index]
            time.sleep(0.002)
        self.errors.append(f"timed out waiting for client message #{index}")
        return None

    def _run(self) -> None:
        index = 0
        try:
            for step in self.steps:
                if "expect" in step:
                    msg = self._next_sent(index)
                    index += 1
                    if msg is None:
                        return
                    if msg.get("method") != step["expect"]:
                        self.errors.append(f"expected {step['expect']}, client sent {msg.get('method')}")
                        return
                    ctx = {"id": msg.get("id"), "workspace": self.workspace}
                    for reply in step.get("reply", []):
                        self.transport.feed(_subst(reply, ctx))
                elif "expect_response_to" in step:
                    msg = self._next_sent(index)
                    index += 1
                    if msg is None:
                        return
                    if msg.get("id") != step["expect_response_to"]:
                        self.errors.append(f"unexpected reply id {msg.get('id')}")
                    elif step.get("expect_error") and "error" not in msg:
                        self.errors.append("expected an error reply")
                    elif "expect_result" in step and msg.get("result") != step["expect_result"]:
                        self.errors.append(f"reply {msg.get('result')!r} != {step['expect_result']!r}")
                elif "feed" in step:
                    for message in step["feed"]:
                        self.transport.feed(_subst(message, {"id": None, "workspace": self.workspace}))
                elif step.get("eof"):
                    self.transport.feed_eof()
        finally:
            self.finished.set()

    def join(self, timeout: float = 5.0) -> None:
        assert self.finished.wait(timeout), "transcript did not finish"
        assert not self.errors, self.errors
