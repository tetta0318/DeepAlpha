"""A scripted in-process App Server (SYNTHETIC) driven through `InMemoryTransport`.

It answers thread/start, thread/resume, thread/turns/list and turn/start like the pinned schema
describes, completing each turn immediately: the `turn/started` notification, the turn/start
response, the final `item/completed` agent message and `turn/completed` follow in that order.
`respond(prompt, params)` supplies the model's final text for each turn.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Callable

from allowance_scheduler.codex.appserver import AppServerClient
from support.in_memory_transport import InMemoryTransport


FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "codex"


class FakeAppServer:
    def __init__(self, respond: Callable[[str, dict[str, Any]], str], on_turn_done: Callable[[], None] | None = None,
                 *, client: bool = True):
        self.transport = InMemoryTransport()
        self.client = AppServerClient(self.transport) if client else None
        self.respond = respond
        self.on_turn_done = on_turn_done
        self.turns: list[dict[str, Any]] = []  # newest last
        self.thread_ids: list[str] = []
        self.turn_params: list[dict[str, Any]] = []
        self.methods: list[str] = []
        self._stop = threading.Event()
        self._index = 0
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self.client is not None:
            self.client.close()
        else:
            self.transport.close()

    def _reply(self, msg: dict[str, Any], result: Any) -> None:
        self.transport.feed({"id": msg["id"], "result": result})

    def _thread_doc(self, tid: str, cwd: str) -> dict[str, Any]:
        return {"id": tid, "cliVersion": "0.163.0", "createdAt": 1, "cwd": cwd, "ephemeral": False,
                "modelProvider": "openai", "preview": "", "projectId": None, "sessionId": "s", "source": "appServer",
                "status": {"type": "idle"}, "turns": [], "updatedAt": 1}

    def _thread_response(self, tid: str, cwd: str) -> dict[str, Any]:
        return {"approvalPolicy": "never", "approvalsReviewer": "user", "cwd": cwd, "model": "m", "modelProvider": "openai",
                "sandbox": {"type": "readOnly"}, "thread": self._thread_doc(tid, cwd)}

    def _loop(self) -> None:
        while not self._stop.is_set():
            if self._index >= len(self.transport.sent):
                time.sleep(0.001)
                continue
            msg = self.transport.sent[self._index]
            self._index += 1
            method = msg.get("method")
            if "id" not in msg or method is None:
                continue
            self.methods.append(method)
            params = msg.get("params") or {}
            if method == "initialize":
                self._reply(msg, {"userAgent": "synthetic", "codexHome": "/synthetic", "platformFamily": "unix",
                                  "platformOs": "macos"})
            elif method in ("account/read", "account/rateLimits/read"):
                name = "account_chatgpt" if method == "account/read" else "rate_limits_multi_bucket"
                self._reply(msg, json.loads((FIXTURES / f"{name}.json").read_text())["response"])
            elif method == "thread/start":
                tid = f"thread-{len(self.thread_ids) + 1:04d}"
                self.thread_ids.append(tid)
                self._reply(msg, self._thread_response(tid, params["cwd"]))
            elif method == "thread/resume":
                self._reply(msg, self._thread_response(params["threadId"], params["cwd"]))
            elif method == "thread/turns/list":
                self._reply(msg, {"data": list(reversed(self.turns)), "nextCursor": None, "backwardsCursor": None})
            elif method == "turn/start":
                self._turn(msg, params)
            else:
                self.transport.feed({"id": msg["id"], "error": {"code": -32601, "message": "unsupported"}})

    def _turn(self, msg: dict[str, Any], params: dict[str, Any]) -> None:
        self.turn_params.append(params)
        prompt = params["input"][0]["text"]
        text = self.respond(prompt, params)
        turn_id = f"turn-{len(self.turns) + 1:04d}"
        thread = params["threadId"]
        item = {"type": "agentMessage", "id": f"{turn_id}-m", "text": text, "phase": "final_answer"}
        user = {"type": "userMessage", "id": f"{turn_id}-u", "clientId": params.get("clientUserMessageId"),
                "content": [{"type": "text", "text": prompt, "text_elements": []}]}
        done = {"id": turn_id, "items": [user, item], "status": "completed", "error": None, "startedAt": 1,
                "completedAt": 2}
        self.turns.append(done)
        running = {"id": turn_id, "items": [], "status": "inProgress", "error": None, "startedAt": 1,
                   "completedAt": None}
        self.transport.feed({"method": "turn/started", "params": {"threadId": thread, "turn": running}})
        self.transport.feed({"id": msg["id"], "result": {"turn": running}})
        if self.on_turn_done is not None:
            self.on_turn_done()
        self.transport.feed({"method": "item/completed", "params": {"threadId": thread, "turnId": turn_id,
                                                                    "completedAtMs": 2000, "item": item}})
        self.transport.feed({"method": "turn/completed", "params": {"threadId": thread, "turn": done}})


def result_json(status="completed", summary="ok", details=None, **kw) -> str:
    body = {"result_version": 1, "status": status, "summary": summary, "evidence": ["checked"],
            "progress_marker": kw.get("progress_marker"), "remaining_work": kw.get("remaining_work"),
            "follow_up_proposals": kw.get("follow_up_proposals", []), "details": details or {}}
    return json.dumps(body)
