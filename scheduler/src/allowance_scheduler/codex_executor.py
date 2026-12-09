"""Phase 3: `Executor` over the Codex App Server (schema of codex-cli 0.163.0).

Everything here uses method and field names from the pinned schema
(`ThreadStartParams`, `TurnStartParams`, `TurnCompletedNotification`, ...). The adapter

- talks only through `GuardedClient`, an explicit method allowlist: it can never purchase
  credits, consume reset credits, log in or out, change accounts or billing routes, run
  free-form commands, or write configuration;
- validates every per-turn setting against an `ExecutorPolicy` (registered execution
  profiles, sandbox and network limits, authorized workspace roots) and refuses before any
  write when a request is outside it;
- correlates turn events by thread id + turn id in `EventTracker` (a `client.subscribe`
  callback, so notifications that arrive before the `turn/start` response are not lost);
- answers server-initiated approval requests from the policy and declines everything beyond
  it (it never escalates);
- maps dispatch results precisely: `SendFailed` -> UNSENT, a definitive JSON-RPC rejection ->
  REJECTED, a correlated response/notification -> ACCEPTED, timeout/disconnect after the
  write -> UNKNOWN (never replayed by the worker).
"""

from __future__ import annotations

import json
import os
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Mapping, Sequence

from .appserver import (
    AppServerClient,
    AppServerError,
    RpcError,
    RpcTimeout,
    SendFailed,
    TransportClosed,
)
from .codex_quota import AccountIdentity, _retry_deadline, check_identity
from .contract import ContractStatus, DispatchGate, ExecutionProfile, live_dispatch_allowed
from .interfaces import (
    Clock,
    DispatchOutcome,
    DispatchResult,
    ExecutorHandle,
    QuotaObservation,
    QuotaReadResult,
    TurnRequest,
    TurnState,
    TurnStatus,
)
from .sanitize import redact_text

# ---------------------------------------------------------------- allowlist

ALLOWED_METHODS = frozenset({
    "initialize",
    "account/read",
    "account/rateLimits/read",
    "thread/start",
    "thread/resume",
    "thread/read",
    "thread/turns/list",
    "turn/start",
    "turn/interrupt",
})
ALLOWED_NOTIFICATIONS = frozenset({"initialized"})

# Documentation of what is refused on purpose (the allowlist above is the enforcement; these
# prefixes additionally produce a clearer error and guard against an accidental allowlist edit).
FORBIDDEN_PREFIXES = (
    "account/rateLimitResetCredit",
    "account/login",
    "account/logout",
    "account/gatewayOAuth",
    "account/sendAddCreditsNudgeEmail",
    "command/exec",
    "config/",
    "fs/",
    "plugin/",
    "mcpServer/",
)


class ForbiddenMethod(AppServerError):
    """The adapter refused a method that is not on the allowlist."""


class ExecutorError(AppServerError):
    """Preparation failed or the adapter refused an unauthorized request (before any model work)."""


class SettingsRejected(ExecutorError):
    """Per-turn settings fall outside the registered policy."""


class GuardedClient:
    """Only allowlisted methods reach the wire."""

    def __init__(self, client: AppServerClient, allowed: frozenset[str] = ALLOWED_METHODS) -> None:
        self._client = client
        self._allowed = allowed

    @property
    def client(self) -> AppServerClient:
        return self._client

    def _check(self, method: str, allowed: frozenset[str]) -> None:
        if method not in allowed or any(method.startswith(p) for p in FORBIDDEN_PREFIXES):
            raise ForbiddenMethod(f"method {method!r} is not allowed by this adapter")

    def request(self, method: str, params: Any = None, timeout: float = 10.0) -> Any:
        self._check(method, self._allowed)
        return self._client.request(method, params, timeout)

    def notify(self, method: str, params: Any = None) -> None:
        self._check(method, ALLOWED_NOTIFICATIONS)
        self._client.notify(method, params)


# ------------------------------------------------------------------- policy


@dataclass(frozen=True)
class ExecutorPolicy:
    """What this deployment lets any turn do. Workload profiles can only narrow it."""

    workspace_roots: tuple[str, ...]
    profiles: tuple[ExecutionProfile, ...]
    allowed_sandboxes: tuple[str, ...] = ("read-only", "workspace-write")
    allow_network: bool = False
    allowed_approval_policies: tuple[str, ...] = ("never",)
    thread_sandbox: str = "read-only"  # sandbox for thread start/resume; turns narrow or widen per profile
    thread_approval_policy: str = "never"
    allowed_commands: frozenset[str] = frozenset()  # exact command strings accepted once when asked
    request_timeout_s: float = 30.0
    dispatch_timeout_s: float = 60.0
    max_prompt_bytes: int = 256 * 1024
    history_page_limit: int = 100
    history_max_pages: int = 20
    service_name: str = "allowance-scheduler"

    def __post_init__(self) -> None:
        if not self.workspace_roots:
            raise ValueError("at least one authorized workspace root is required")
        if not self.profiles:
            raise ValueError("at least one registered execution profile is required")
        for sandbox in (*self.allowed_sandboxes, self.thread_sandbox):
            if sandbox not in ("read-only", "workspace-write"):
                raise ValueError(f"unsupported sandbox {sandbox!r}; danger-full-access is never allowed")
        object.__setattr__(self, "workspace_roots", tuple(os.path.realpath(r) for r in self.workspace_roots))

    @property
    def default_profile(self) -> ExecutionProfile:
        return self.profiles[0]


@dataclass(frozen=True)
class TurnSettings:
    model: str
    effort: str
    service_tier: str
    sandbox: str
    network: bool
    approval_policy: str
    output_schema: Mapping[str, Any] | None


_SETTING_KEYS = frozenset({"model", "effort", "service_tier", "sandbox", "network", "approval_policy",
                           "output_schema"})


def path_within(path: str, roots: Sequence[str]) -> bool:
    real = os.path.realpath(path)
    return any(real == r or real.startswith(r.rstrip(os.sep) + os.sep) for r in roots)


def validate_settings(settings: Mapping[str, Any], policy: ExecutorPolicy) -> TurnSettings:
    unknown = sorted(set(settings) - _SETTING_KEYS)
    if unknown:
        raise SettingsRejected(f"unknown settings: {', '.join(unknown)}")
    for key in ("model", "effort", "service_tier", "sandbox"):
        if not isinstance(settings.get(key), str) or not settings[key]:
            raise SettingsRejected(f"setting {key!r} is required")
    profile = ExecutionProfile(settings["model"], settings["effort"], settings["service_tier"])
    if profile not in policy.profiles:
        raise SettingsRejected("execution profile is not registered")
    sandbox = settings["sandbox"]
    if sandbox not in policy.allowed_sandboxes:
        raise SettingsRejected(f"sandbox {sandbox!r} is not allowed")
    network = settings.get("network", False)
    if not isinstance(network, bool):
        raise SettingsRejected("network must be a boolean")
    if network and not policy.allow_network:
        raise SettingsRejected("network access is not allowed")
    approval = settings.get("approval_policy", "never")
    if approval not in policy.allowed_approval_policies:
        raise SettingsRejected(f"approval policy {approval!r} is not allowed")
    schema = settings.get("output_schema")
    if schema is not None:
        if not isinstance(schema, Mapping):
            raise SettingsRejected("output_schema must be an object")
        try:
            json.dumps(schema)
        except (TypeError, ValueError) as exc:
            raise SettingsRejected("output_schema is not JSON") from exc
    return TurnSettings(profile.model, profile.effort, profile.service_tier, sandbox, network, approval, schema)


def sandbox_policy(sandbox: str, network: bool, workspace: str) -> dict[str, Any]:
    """`SandboxPolicy` of the schema. The only writable root is the task workspace."""
    if sandbox == "read-only":
        return {"type": "readOnly", "networkAccess": network}
    if sandbox == "workspace-write":
        return {"type": "workspaceWrite", "writableRoots": [workspace], "networkAccess": network,
                "excludeSlashTmp": True, "excludeTmpdirEnvVar": True}
    raise SettingsRejected(f"unsupported sandbox {sandbox!r}")


# ----------------------------------------------------------- event tracking

_TERMINAL = ("completed", "interrupted", "failed")


@dataclass
class TurnRecord:
    thread_id: str
    turn_id: str
    started: bool = False
    status: str | None = None  # inProgress | completed | interrupted | failed
    error: Mapping[str, Any] | None = None
    duplicate_terminals: int = 0
    conflict: bool = False
    messages: list[tuple[str | None, str]] = field(default_factory=list)  # (phase, text) of agentMessage items
    _item_ids: set = field(default_factory=set)

    @property
    def terminal(self) -> bool:
        return self.status in _TERMINAL


def agent_messages(items: Any) -> list[tuple[str | None, str]]:
    out: list[tuple[str | None, str]] = []
    if isinstance(items, list):
        for item in items:
            if isinstance(item, dict) and item.get("type") == "agentMessage" and isinstance(item.get("text"), str):
                phase = item.get("phase")
                out.append((phase if isinstance(phase, str) else None, item["text"]))
    return out


class EventTracker:
    """Thread-safe cache of correlated turn events. Fed from the reader thread."""

    def __init__(self, max_turns: int = 256, max_text_bytes: int = 1_000_000) -> None:
        self._lock = threading.Lock()
        self._turns: OrderedDict[tuple[str, str], TurnRecord] = OrderedDict()
        self._max_turns = max_turns
        self._max_text = max_text_bytes
        self.unrelated_events = 0

    def _record(self, thread_id: str, turn_id: str) -> TurnRecord:
        key = (thread_id, turn_id)
        rec = self._turns.get(key)
        if rec is None:
            rec = self._turns[key] = TurnRecord(thread_id, turn_id)
            while len(self._turns) > self._max_turns:
                self._turns.popitem(last=False)
        return rec

    def apply_turn(self, thread_id: str, turn: Any, *, from_start: bool) -> None:
        """Fold a `Turn` (from turn/started, turn/completed or a turn/start response) in."""
        if not isinstance(turn, dict) or not isinstance(turn.get("id"), str) or not turn["id"]:
            return
        status = turn.get("status")
        with self._lock:
            rec = self._record(thread_id, turn["id"])
            if from_start:
                rec.started = True
            if status in _TERMINAL:
                if rec.terminal:
                    if rec.status == status:
                        rec.duplicate_terminals += 1
                    else:
                        rec.conflict = True
                else:
                    rec.status = status
                    rec.error = turn.get("error") if isinstance(turn.get("error"), dict) else None
                    for phase, text in agent_messages(turn.get("items")):
                        self._add_message(rec, None, phase, text)
            elif status == "inProgress" and rec.status is None:
                rec.status = "inProgress"

    def _add_message(self, rec: TurnRecord, item_id: Any, phase: str | None, text: str) -> None:
        if isinstance(item_id, str):
            if item_id in rec._item_ids:
                return
            rec._item_ids.add(item_id)
        rec.messages.append((phase, text[: self._max_text]))

    def on_notification(self, note: Any) -> None:
        method, params = getattr(note, "method", None), getattr(note, "params", None)
        if not isinstance(params, dict) or not isinstance(params.get("threadId"), str):
            return
        thread_id = params["threadId"]
        if method == "turn/started":
            self.apply_turn(thread_id, params.get("turn"), from_start=True)
        elif method == "turn/completed":
            self.apply_turn(thread_id, params.get("turn"), from_start=False)
        elif method == "item/completed":
            item, turn_id = params.get("item"), params.get("turnId")
            if isinstance(turn_id, str) and isinstance(item, dict) and item.get("type") == "agentMessage" \
                    and isinstance(item.get("text"), str):
                phase = item.get("phase")
                with self._lock:
                    self._add_message(self._record(thread_id, turn_id), item.get("id"),
                                      phase if isinstance(phase, str) else None, item["text"])

    def get(self, thread_id: str, turn_id: str) -> TurnRecord | None:
        with self._lock:
            return self._turns.get((thread_id, turn_id))

    def started_turns(self, thread_id: str) -> list[TurnRecord]:
        with self._lock:
            return [r for (t, _), r in self._turns.items() if t == thread_id and r.started]


# ------------------------------------------------------------- classification

_USAGE_LIMIT = {"usageLimitExceeded", "rateLimitExceeded", "sessionBudgetExceeded"}
_REJECTING = {"unauthorized", "badRequest", "contextWindowExceeded", "cyberPolicy", "serverOverloaded",
              "flexUnavailable", "activeTurnNotSteerable", "misalignmentPolicyViolation"}
# JSON-RPC: invalid request/method/params; -32001 is the app-server's documented "overloaded" error.
_REJECTING_CODES = {-32600, -32601, -32602, -32001}


def error_info_name(info: Any) -> str | None:
    if isinstance(info, str):
        return info
    if isinstance(info, dict) and len(info) == 1:
        return next(iter(info))
    return None


def classify_dispatch_error(err: RpcError, now: datetime) -> DispatchResult:
    """A JSON-RPC error answers the request, but only documented errors prove nothing started."""
    data = err.data if isinstance(err.data, dict) else {}
    info = error_info_name(data.get("codexErrorInfo", err.data if isinstance(err.data, str) else None))
    text = err.message.lower()
    status = data.get("httpStatus") or data.get("status")
    detail = redact_text(f"rpc {err.code}: {err.message}")
    if info in _USAGE_LIMIT or status == 429 or "usage limit" in text or "rate limit" in text:
        return DispatchResult(DispatchOutcome.REJECTED, detail=f"usage_limit: {detail}",
                              retry_at=_retry_deadline(err.data, now))
    if info in _REJECTING or status in (401, 403) or err.code in _REJECTING_CODES:
        return DispatchResult(DispatchOutcome.REJECTED, detail=detail)
    return DispatchResult(DispatchOutcome.UNKNOWN, detail=f"unclassified error: {detail}")


# -------------------------------------------------------------- the executor

_DECLINES: dict[str, Mapping[str, Any]] = {
    "item/commandExecution/requestApproval": {"decision": "decline"},
    "item/fileChange/requestApproval": {"decision": "decline"},
    "item/permissions/requestApproval": {"permissions": {}},
    "item/tool/requestUserInput": {"answers": {}},
    "mcpServer/elicitation/request": {"action": "decline"},
    "item/tool/call": {"contentItems": [], "success": False},
    "applyPatchApproval": {"decision": "denied"},
    "execCommandApproval": {"decision": "denied"},
}
# Not answered at all (default JSON-RPC error): the adapter never supplies credentials or attestations.
_UNANSWERED = ("account/chatgptAuthTokens/refresh", "attestation/generate")


class CodexExecutor:
    def __init__(self, client: AppServerClient, policy: ExecutorPolicy, *, clock: Clock | None = None,
                 dispatch_guard: Callable[[], str | None] | None = None) -> None:
        """`dispatch_guard` runs before every turn/start; a returned reason refuses the dispatch (UNSENT)."""
        self._client = client
        self._guard = dispatch_guard
        self._rpc = GuardedClient(client)
        self.policy = policy
        self.clock = clock
        self.tracker = EventTracker()
        self.approval_log: list[dict[str, Any]] = []  # method + decision only, never command text
        self._threads: set[str] = set()
        self._workspaces: dict[str, str] = {}
        self._owner: dict[str, str] = {}  # turn id -> attempt id
        self._correlation: dict[str, str] = {}  # attempt id -> correlation id
        client.subscribe(self.tracker.on_notification)
        client.set_server_request_handler(self._handle_server_request)

    # ---------------------------------------------------------- approvals
    def _handle_server_request(self, method: str, params: Any) -> Mapping[str, Any] | None:
        if method in _UNANSWERED or method not in _DECLINES:
            self.approval_log.append({"method": method, "decision": "unanswered"})
            return None
        decision = _DECLINES[method]
        if method == "item/commandExecution/requestApproval" and self._command_allowed(params):
            decision = {"decision": "accept"}  # once, exactly the registered command, no amendments
        self.approval_log.append({"method": method, "decision": next(iter(decision.values()))
                                  if len(decision) == 1 and isinstance(next(iter(decision.values())), str)
                                  else "declined"})
        return decision

    def _command_allowed(self, params: Any) -> bool:
        if not isinstance(params, dict) or not self.policy.allowed_commands:
            return False
        thread_id, command, cwd = params.get("threadId"), params.get("command"), params.get("cwd")
        workspace = self._workspaces.get(thread_id) if isinstance(thread_id, str) else None
        return (
            isinstance(command, str) and command in self.policy.allowed_commands
            and workspace is not None and isinstance(cwd, str) and path_within(cwd, [workspace])
            and not params.get("networkApprovalContext")
        )

    # ------------------------------------------------------------ prepare
    def _authorized_workspace(self, workspace: str) -> str:
        if not path_within(workspace, self.policy.workspace_roots):
            raise ExecutorError("workspace is outside the authorized roots")
        return os.path.realpath(workspace)

    def prepare(self, attempt_id: str, workspace: str, thread_id: str | None) -> ExecutorHandle:
        ws = self._authorized_workspace(workspace)
        default = self.policy.default_profile
        base: dict[str, Any] = {
            "cwd": ws, "model": default.model, "serviceTier": default.service_tier,
            "approvalPolicy": self.policy.thread_approval_policy, "approvalsReviewer": "user",
            "sandbox": self.policy.thread_sandbox,
        }
        timeout = self.policy.request_timeout_s
        if thread_id is None:
            resp = self._rpc.request("thread/start", {**base, "ephemeral": False,
                                                      "serviceName": self.policy.service_name}, timeout)
            known: list[str] = []
            reliable = True
        else:
            resp = self._rpc.request("thread/resume", {**base, "threadId": thread_id, "excludeTurns": True}, timeout)
            known, reliable = self._turn_ids(thread_id)
        thread = resp.get("thread") if isinstance(resp, dict) else None
        new_id = thread.get("id") if isinstance(thread, dict) else None
        if not isinstance(new_id, str) or not new_id or (thread_id is not None and new_id != thread_id):
            raise ExecutorError("thread response lacks the expected thread id")
        echoed = resp.get("cwd")
        if not isinstance(echoed, str) or os.path.realpath(echoed) != ws:
            raise ExecutorError("thread cwd does not match the authorized workspace")
        self._threads.add(new_id)
        self._workspaces[new_id] = ws
        return ExecutorHandle(attempt_id, new_id, ws, {
            "adapter": "codex-app-server", "known_turn_ids": known, "history_reliable": reliable,
            "known_turn_count": len(known)})

    def _turn_ids(self, thread_id: str) -> tuple[list[str], bool]:
        ids: list[str] = []
        cursor: str | None = None
        for _ in range(self.policy.history_max_pages):
            params: dict[str, Any] = {"threadId": thread_id, "itemsView": "notLoaded",
                                      "limit": self.policy.history_page_limit, "sortDirection": "desc"}
            if cursor:
                params["cursor"] = cursor
            try:
                page = self._rpc.request("thread/turns/list", params, self.policy.request_timeout_s)
            except (RpcError, RpcTimeout, TransportClosed):
                return ids, False
            data = page.get("data") if isinstance(page, dict) else None
            if not isinstance(data, list):
                return ids, False
            for turn in data:
                if not isinstance(turn, dict) or not isinstance(turn.get("id"), str):
                    return ids, False
                ids.append(turn["id"])
            cursor = page.get("nextCursor")
            if not cursor:
                return ids, True
        return ids, False  # more history than we are willing to page: not a reliable baseline

    # ----------------------------------------------------------- dispatch
    def dispatch(self, handle: ExecutorHandle, request: TurnRequest) -> DispatchResult:
        if not handle.thread_id:
            return DispatchResult(DispatchOutcome.UNSENT, detail="no thread")
        try:
            settings = validate_settings(request.settings, self.policy)
            workspace = self._authorized_workspace(handle.workspace)
        except ExecutorError as exc:
            return DispatchResult(DispatchOutcome.UNSENT, detail=redact_text(str(exc)))
        if len(request.prompt.encode("utf-8")) > self.policy.max_prompt_bytes or not request.prompt.strip():
            return DispatchResult(DispatchOutcome.UNSENT, detail="prompt is empty or too large")
        if self._guard is not None:
            try:
                refusal = self._guard()
            except Exception as exc:  # noqa: BLE001 - a broken guard refuses
                refusal = f"guard raised {type(exc).__name__}"
            if refusal:
                return DispatchResult(DispatchOutcome.UNSENT, detail=f"dispatch guard: {redact_text(refusal)}")
        params: dict[str, Any] = {
            "threadId": handle.thread_id,
            "input": [{"type": "text", "text": request.prompt, "text_elements": []}],
            "cwd": workspace,
            "model": settings.model,
            "effort": settings.effort,
            "serviceTierForTurn": settings.service_tier,  # "default" is standard speed
            "approvalPolicy": settings.approval_policy,
            "approvalsReviewer": "user",
            "sandboxPolicy": sandbox_policy(settings.sandbox, settings.network, workspace),
            "clientUserMessageId": request.correlation_id,
        }
        if settings.output_schema is not None:
            params["outputSchema"] = dict(settings.output_schema)
        self._correlation[handle.attempt_id] = request.correlation_id
        known = set(handle.data.get("known_turn_ids") or [])
        try:
            resp = self._rpc.request("turn/start", params, self.policy.dispatch_timeout_s)
        except SendFailed as exc:
            return DispatchResult(DispatchOutcome.UNSENT, detail=f"not written: {redact_text(str(exc))}")
        except RpcError as exc:
            return classify_dispatch_error(exc, self.clock.now() if self.clock else datetime.now().astimezone())
        except (RpcTimeout, TransportClosed) as exc:
            # The line was written. A correlated turn/started is authoritative evidence; nothing else is.
            turn_id = self._started_after(handle, known)
            if turn_id:
                return self._accepted(handle, turn_id, f"started notification after {type(exc).__name__}")
            return DispatchResult(DispatchOutcome.UNKNOWN, detail=f"{type(exc).__name__} after write")
        turn = resp.get("turn") if isinstance(resp, dict) else None
        turn_id = turn.get("id") if isinstance(turn, dict) else None
        if not isinstance(turn_id, str) or not turn_id:
            return DispatchResult(DispatchOutcome.UNKNOWN, detail="turn/start response lacks a turn id")
        self.tracker.apply_turn(handle.thread_id, turn, from_start=True)
        return self._accepted(handle, turn_id, "")

    def _accepted(self, handle: ExecutorHandle, turn_id: str, detail: str) -> DispatchResult:
        self._owner[turn_id] = handle.attempt_id
        return DispatchResult(DispatchOutcome.ACCEPTED, turn_id=turn_id, detail=detail)

    def _new_turn_candidates(self, handle: ExecutorHandle, known: set[str]) -> list[str]:
        assert handle.thread_id
        return [r.turn_id for r in self.tracker.started_turns(handle.thread_id)
                if r.turn_id not in known and self._owner.get(r.turn_id, handle.attempt_id) == handle.attempt_id]

    def _started_after(self, handle: ExecutorHandle, known: set[str]) -> str | None:
        found = self._new_turn_candidates(handle, known)
        return found[0] if len(found) == 1 else None

    # ------------------------------------------------------------ inspect
    def inspect(self, handle: ExecutorHandle, turn_id: str | None) -> TurnState:
        thread = handle.thread_id
        if not thread:
            return TurnState(TurnStatus.UNKNOWN, turn_id, detail="no thread")
        known = set(handle.data.get("known_turn_ids") or [])
        if turn_id is None:
            turn_id = self._started_after(handle, known)
        rec = self.tracker.get(thread, turn_id) if turn_id else None
        if rec is not None:
            if rec.conflict:
                return TurnState(TurnStatus.UNKNOWN, turn_id, detail="conflicting terminal notifications")
            if rec.terminal:
                return self._terminal_state(handle, rec)
            if rec.started and not self._client.closed:
                return TurnState(TurnStatus.RUNNING, turn_id)
        return self._inspect_history(handle, turn_id, known)

    def _terminal_state(self, handle: ExecutorHandle, rec: TurnRecord) -> TurnState:
        messages = rec.messages
        if rec.status == "completed" and not messages and handle.thread_id:
            turns = self._history(handle.thread_id)  # notifications carried no text: ask the history
            turn = next((t for t in turns or [] if t["id"] == rec.turn_id), None)
            if turn is not None:
                messages = agent_messages(turn.get("items"))
        return self._state_for(rec.turn_id, rec.status or "", rec.error, messages)

    def _final_output(self, messages: list[tuple[str | None, str]]) -> dict[str, Any]:
        text: str | None = None
        for phase, body in messages:
            if phase == "final_answer":
                text = body
        if text is None and messages:
            text = messages[-1][1]
        structured: Any = None
        if text is not None:
            stripped = text.strip()
            if stripped[:1] in ("{", "["):
                try:
                    structured = json.loads(stripped)
                except ValueError:
                    structured = None
        return {"final_text": text, "structured": structured, "agent_message_count": len(messages)}

    def _state_for(self, turn_id: str, status: str, error: Any, messages: list[tuple[str | None, str]]) -> TurnState:
        if status == "completed":
            return TurnState(TurnStatus.COMPLETED, turn_id, output=self._final_output(messages))
        if status == "interrupted":
            return TurnState(TurnStatus.INTERRUPTED, turn_id, detail="interrupted")
        info = error_info_name(error.get("codexErrorInfo")) if isinstance(error, dict) else None
        message = redact_text(str(error.get("message", ""))) if isinstance(error, dict) else ""
        return TurnState(TurnStatus.FAILED, turn_id, detail=f"failed: {info or 'unspecified'}: {message}".strip())

    def _history(self, thread_id: str) -> list[dict[str, Any]] | None:
        try:
            page = self._rpc.request("thread/turns/list", {
                "threadId": thread_id, "itemsView": "full", "limit": 20, "sortDirection": "desc"},
                self.policy.request_timeout_s)
        except (RpcError, RpcTimeout, TransportClosed):
            return None
        data = page.get("data") if isinstance(page, dict) else None
        if not isinstance(data, list) or not all(isinstance(t, dict) and isinstance(t.get("id"), str) for t in data):
            return None
        return data

    def _thread_active(self, thread_id: str) -> bool:
        try:
            resp = self._rpc.request("thread/read", {"threadId": thread_id, "includeTurns": False},
                                     self.policy.request_timeout_s)
        except (RpcError, RpcTimeout, TransportClosed):
            return False
        thread = resp.get("thread") if isinstance(resp, dict) else None
        status = thread.get("status") if isinstance(thread, dict) else None
        return isinstance(status, dict) and status.get("type") == "active"

    def _inspect_history(self, handle: ExecutorHandle, turn_id: str | None, known: set[str]) -> TurnState:
        thread = handle.thread_id
        assert thread
        turns = self._history(thread)
        if turns is None:
            return TurnState(TurnStatus.UNKNOWN, turn_id, detail="thread history unavailable")
        if turn_id is None:
            new = [t for t in turns if t["id"] not in known
                   and self._owner.get(t["id"], handle.attempt_id) == handle.attempt_id]
            correlation = self._correlation.get(handle.attempt_id)
            if correlation and len(new) > 1:
                new = [t for t in new if any(
                    isinstance(i, dict) and i.get("type") == "userMessage" and i.get("clientId") == correlation
                    for i in t.get("items") or [])]
            if not new:
                if handle.data.get("history_reliable") is True:
                    return TurnState(TurnStatus.NOT_FOUND, None, detail="no turn after the baseline")
                return TurnState(TurnStatus.UNKNOWN, None, detail="baseline history was unreliable")
            if len(new) > 1:
                return TurnState(TurnStatus.UNKNOWN, None, detail="more than one turn after the baseline")
            turn_id = new[0]["id"]
        turn = next((t for t in turns if t["id"] == turn_id), None)
        if turn is None:
            return TurnState(TurnStatus.NOT_FOUND, turn_id, detail="turn not in thread history")
        status = turn.get("status")
        if status in _TERMINAL:
            return self._state_for(turn_id, status, turn.get("error"), agent_messages(turn.get("items")))
        if status == "inProgress":
            if not self._client.closed and self._thread_active(thread):
                return TurnState(TurnStatus.RUNNING, turn_id)
            return TurnState(TurnStatus.UNKNOWN, turn_id, detail="turn in progress but thread is not observably active")
        return TurnState(TurnStatus.UNKNOWN, turn_id, detail="unrecognized turn status")

    # ---------------------------------------------------------- interrupt
    def interrupt(self, handle: ExecutorHandle, turn_id: str) -> None:
        if not handle.thread_id:
            raise ExecutorError("no thread to interrupt")
        # The acknowledgement is not terminal evidence; the worker keeps polling inspect().
        self._rpc.request("turn/interrupt", {"threadId": handle.thread_id, "turnId": turn_id},
                          self.policy.request_timeout_s)


# ------------------------------------------------------------------ live gate

REASON_OBSERVATION_UNAVAILABLE = "observation_unavailable"
REASON_OBSERVATION_STALE = "observation_stale"
REASON_ORDINARY_USAGE_UNKNOWN = "ordinary_usage_unknown"
REASON_ORDINARY_USAGE_NOT_ALLOWED = "ordinary_usage_not_allowed"
REASON_IDENTITY_UNREADABLE = "identity_unreadable"


def check_live_gate(
    status: ContractStatus,
    client: AppServerClient | GuardedClient,
    profile: ExecutionProfile,
    *,
    observed_version: str | None,
    observed_schema_digest: str | None,
    pinned_fingerprint: str | None,
    observation: QuotaReadResult,
    clock: Clock,
    scope_id: str = "default",
    max_observation_age_s: float = 60.0,
    timeout: float = 15.0,
) -> DispatchGate:
    """P0.4 gate plus live checks: identity (`account/read`) and the observation's eligibility.

    `ordinary_usage_allowed` of None (unknown) or False refuses; a failed or stale observation refuses.
    Pinned identity is mandatory here: without a pinned fingerprint the identity cannot be proven.
    """
    rpc = client if isinstance(client, GuardedClient) else GuardedClient(client)
    extra: list[str] = []
    identity_ok = False
    started = clock.now()
    try:
        account = rpc.request("account/read", {"refreshToken": False}, timeout)
    except AppServerError:
        account = None
        extra.append(REASON_IDENTITY_UNREADABLE)
    if account is not None and pinned_fingerprint is not None:
        identity = check_identity(account, pinned_fingerprint, scope_id=scope_id, requested_at=started,
                                  received_at=clock.now())
        identity_ok = isinstance(identity, AccountIdentity)
    mapping_revision = None
    if isinstance(observation, QuotaObservation):
        mapping_revision = observation.mapping_revision
        if clock.monotonic() - observation.received_mono > max_observation_age_s:
            extra.append(REASON_OBSERVATION_STALE)
        allowed = observation.evidence.get("ordinary_usage_allowed")
        if allowed is None:
            extra.append(REASON_ORDINARY_USAGE_UNKNOWN)
        elif allowed is not True:
            extra.append(REASON_ORDINARY_USAGE_NOT_ALLOWED)
    else:
        extra.append(REASON_OBSERVATION_UNAVAILABLE)
    gate = live_dispatch_allowed(status, observed_version, observed_schema_digest, profile, identity_ok,
                                 mapping_revision)
    reasons = tuple(gate.reasons) + tuple(extra)
    return DispatchGate(not reasons, reasons)
