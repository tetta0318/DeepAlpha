"""Phase 2: attempt lifecycle transactions (claim, dispatch intent, release, resolve, reconcile).

Each function is one short `BEGIN IMMEDIATE` transaction with expected-state checks.
`pre_commit` callbacks run inside the transaction just before COMMIT; tests use them to
simulate a kill that must leave nothing behind.
Public: claim, commit_dispatch_intent, release_attempt, resolve_attempt, reconcile_attempt. Imports core, interfaces and epoch only.
"""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Callable, Mapping

from ..interfaces import (
    ExecutorHandle,
    ResultStatus,
    WorkloadFailure,
    WorkloadFailureKind,
    WorkloadResult,
)
from .policy import backoff_delay, local_day, PolicyConfig
from .recovery import RecoveryReason, recovery_text
from .store import (
    DISPATCHING,
    PREPARED,
    RELEASED,
    RESOLVED,
    RUNNING,
    SETTLING,
    Rec,
    StateConflict,
    Store,
    dumps,
    iso,
    loads,
    req_dt,
)
from .taskqueue import decode_task

# ------------------------------------------------------------ serialization


def result_to_dict(r: WorkloadResult) -> dict:
    return {
        "status": r.status.value, "summary": r.summary, "progress_marker": r.progress_marker,
        "remaining_work": r.remaining_work, "artifacts": [dict(a) for a in r.artifacts], "evidence": dict(r.evidence),
    }


def result_from_dict(d: Mapping[str, Any] | None) -> WorkloadResult | None:
    if d is None:
        return None
    return WorkloadResult(
        status=ResultStatus(d["status"]), summary=d["summary"], progress_marker=d.get("progress_marker"),
        remaining_work=d.get("remaining_work"), artifacts=tuple(d.get("artifacts") or ()),
        evidence=d.get("evidence") or {},
    )


def workload_failure_to_dict(f: WorkloadFailure) -> dict:
    return {"kind": f.kind.value, "detail": f.detail, "retryable": f.retryable}


def workload_failure_from_dict(d: Mapping[str, Any] | None) -> WorkloadFailure | None:
    if d is None:
        return None
    return WorkloadFailure(WorkloadFailureKind(d["kind"]), d["detail"], d.get("retryable", False))


def handle_to_dict(h: ExecutorHandle) -> dict:
    return {"attempt_id": h.attempt_id, "thread_id": h.thread_id, "workspace": h.workspace, "data": dict(h.data)}


def handle_from_dict(d: Mapping[str, Any]) -> ExecutorHandle:
    return ExecutorHandle(d["attempt_id"], d.get("thread_id"), d["workspace"], d.get("data") or {})


@dataclass(frozen=True)
class Charge:
    status: str  # settled | unavailable | reconciled
    charged_bp: int
    evidence: Mapping[str, Any] = field(default_factory=dict)


# ------------------------------------------------------------------- claim


def claim(
    store: Store, *, scope_id: str, task_id: str, expected_checkpoint_revision: int, slice_name: str,
    estimates_bp: Mapping[str, int], reserve_bp: int, admission_observation_id: str | None, policy_revision: str,
    claim_day: date, now: datetime, pre_commit: Callable[[], None] | None = None,
) -> Rec:
    """Task active + `prepared` attempt + reservation, in one transaction."""
    attempt_id = uuid.uuid4().hex
    try:
        with store.tx() as c:
            scope = c.execute("SELECT * FROM scope WHERE scope_id=?", (scope_id,)).fetchone()
            if scope is None or scope["paused"] or scope["stopped"] or not scope["verified"]:
                raise StateConflict("scope is paused, stopped, unverified or unknown")
            if scope["policy_revision"] != policy_revision:
                raise StateConflict("policy revision changed")
            if c.execute("SELECT 1 FROM attempt WHERE scope_id=? AND phase NOT IN ('resolved','released')",
                         (scope_id,)).fetchone():
                raise StateConflict("an attempt is already outstanding")
            row = c.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
            if row is None or row["state"] != "queued" or row["scope_id"] != scope_id:
                raise StateConflict("task is not queued")
            t = Rec(row)
            if t.checkpoint_revision != expected_checkpoint_revision:
                raise StateConflict("checkpoint revision changed")
            if req_dt(t.runnable_at) > now or (t.retry_at and req_dt(t.retry_at) > now):
                raise StateConflict("task is not runnable yet")
            if t.deadline and req_dt(t.deadline) <= now:
                raise StateConflict("task expired")
            retry = loads(t.retry_json)
            if retry.get("max_started_turns") is not None and t.started_turns >= retry["max_started_turns"]:
                raise StateConflict("started-turn limit reached")
            unmet = c.execute(
                "SELECT 1 FROM dependency d JOIN task p ON p.task_id=d.prerequisite_id"
                " WHERE d.task_id=? AND p.state<>'succeeded'", (task_id,)).fetchone()
            if unmet:
                raise StateConflict("prerequisites are not satisfied")
            ordinal = c.execute("SELECT COALESCE(MAX(ordinal),0)+1 AS n FROM attempt WHERE task_id=?",
                                (task_id,)).fetchone()["n"]
            c.execute(
                "INSERT INTO attempt (attempt_id, task_id, scope_id, ordinal, slice_name, slice_revision, project_revision,"
                " policy_revision, phase, claim_day, claimed_at, checkpoint_revision, admission_observation_id, updated_at)"
                " VALUES (?,?,?,?,?,?,?,?,'prepared',?,?,?,?,?)",
                (attempt_id, task_id, scope_id, ordinal, slice_name,
                 hashlib.sha256(dumps(dict(estimates_bp)).encode()).hexdigest()[:16], t.request_hash[:16],
                 policy_revision, claim_day.isoformat(), iso(now), t.checkpoint_revision, admission_observation_id,
                 iso(now)),
            )
            c.execute(
                "INSERT INTO ledger (attempt_id, scope_id, claim_day, reserved_bp, status, updated_at)"
                " VALUES (?,?,?,?,'reserved',?)", (attempt_id, scope_id, claim_day.isoformat(), reserve_bp, iso(now)))
            folded = float(t.eligible_wait_s)
            if t.eligible_since and now > req_dt(t.eligible_since):
                folded += (now - req_dt(t.eligible_since)).total_seconds()
            store.transition_task(c, task_id, "active", f"claimed attempt {ordinal}", now, expected_from="queued",
                                  attempt_id=attempt_id,
                                  updates={"eligible_since": None, "eligible_wait_s": folded},
                                  detail={"slice": slice_name, "reserve_bp": reserve_bp})
            if pre_commit is not None:
                pre_commit()
    except sqlite3.IntegrityError as exc:
        raise StateConflict(f"claim violated an invariant: {exc}") from exc
    return store.get_attempt(attempt_id)


def save_handle(store: Store, now: datetime, attempt_id: str, handle: ExecutorHandle) -> None:
    with store.tx() as c:
        a = Rec(c.execute("SELECT task_id FROM attempt WHERE attempt_id=?", (attempt_id,)).fetchone())
        store.cas("attempt", "attempt_id", attempt_id, {"phase": PREPARED},
                  {"handle_json": dumps(handle_to_dict(handle)), "updated_at": iso(now)})
        if handle.thread_id:
            c.execute("UPDATE task SET thread_id=? WHERE task_id=?", (handle.thread_id, a.task_id))


# ------------------------------------------------------------ dispatch intent


def commit_dispatch_intent(
    store: Store, now: datetime, attempt_id: str, *, baseline_observation_id: str, config: PolicyConfig,
    turn_deadline: datetime, dispatch_deadline: datetime,
    on_commit: Callable[[sqlite3.Connection], None] | None = None,
) -> tuple[str, ...]:
    """Commit `dispatching` before any write that can start model work.

    Returns () on success. If a control, calendar, policy or task condition no longer holds
    the attempt is released in the same transaction (definitely unsent) and the reasons are returned.
    `on_commit` runs inside the same transaction once the intent is accepted (kickstart bookkeeping).
    """
    with store.tx() as c:
        att = Rec(c.execute("SELECT * FROM attempt WHERE attempt_id=?", (attempt_id,)).fetchone())
        if att.phase != PREPARED:
            raise StateConflict(f"attempt is {att.phase!r}, expected prepared")
        scope = Rec(c.execute("SELECT * FROM scope WHERE scope_id=?", (att.scope_id,)).fetchone())
        task = Rec(c.execute("SELECT * FROM task WHERE task_id=?", (att.task_id,)).fetchone())
        reasons: list[str] = []
        if task.state != "active":
            raise StateConflict(f"task is {task.state!r}, expected active")
        if scope.paused:
            reasons.append("paused")
        if scope.stopped:
            reasons.append("stopped")
        if not scope.verified:
            reasons.append("scope_unverified")
        if scope.policy_revision != att.policy_revision:
            reasons.append("policy_revision_changed")
        if local_day(config, now).isoformat() != att.claim_day:
            reasons.append("day_changed")
        if task.deadline and req_dt(task.deadline) <= now:
            reasons.append("task_expired")
        if reasons:
            release_in_tx(store, c, att, now, reason="dispatch intent refused: " + ",".join(reasons),
                          expire=("task_expired" in reasons))
            return tuple(reasons)
        store.cas("attempt", "attempt_id", attempt_id, {"phase": PREPARED}, {
            "phase": DISPATCHING, "baseline_observation_id": baseline_observation_id,
            "correlation_id": uuid.uuid4().hex, "dispatch_deadline": iso(dispatch_deadline),
            "turn_deadline": iso(turn_deadline), "updated_at": iso(now)})
        c.execute("UPDATE task SET started_turns=started_turns+1, eligible_wait_s=0, eligible_since=NULL,"
                  " waiting_since=?, updated_at=? WHERE task_id=?", (iso(now), iso(now), att.task_id))
        if on_commit is not None:
            on_commit(c)
        return ()


def ack_running(store: Store, now: datetime, attempt_id: str, turn_id: str) -> None:
    with store.tx():
        store.cas("attempt", "attempt_id", attempt_id, {"phase": (DISPATCHING, RUNNING)},
                  {"phase": RUNNING, "turn_id": turn_id, "recovery_reason": None, "updated_at": iso(now)})


def set_recovery_reason(store: Store, now: datetime, attempt_id: str, reason: RecoveryReason,
                        detail: str = "") -> None:
    with store.tx():
        store.cas("attempt", "attempt_id", attempt_id, {"phase": (DISPATCHING, RUNNING, SETTLING)},
                  {"recovery_reason": recovery_text(reason, detail), "updated_at": iso(now)})


def mark_interrupt(store: Store, now: datetime, attempt_id: str, reasons: list[str]) -> None:
    with store.tx() as c:
        att = Rec(c.execute("SELECT diagnostics_json FROM attempt WHERE attempt_id=?", (attempt_id,)).fetchone())
        diag = loads(att.diagnostics_json, {})
        diag["interrupt_reasons"] = reasons
        store.cas("attempt", "attempt_id", attempt_id, {"phase": (DISPATCHING, RUNNING), "interrupt_requested": 0},
                  {"interrupt_requested": 1, "diagnostics_json": dumps(diag), "updated_at": iso(now)})


# ------------------------------------------------------------------ outcomes


def _failure_outcome(task: Rec, cls: str, retryable: bool, now: datetime, rng_value: float, *,
                     transient: bool, started_turns: int) -> tuple[str, str, dict]:
    retry = task.retry
    counts = dict(task.failure_counts)
    if transient:
        n = task.transient_failures + 1
        updates: dict[str, Any] = {"transient_failures": n}
        limit, exhausted = retry.transient_retry_limit, "transient_retries_exhausted"
    else:
        counts[cls] = counts.get(cls, 0) + 1
        n = counts[cls]
        updates = {"failure_counts_json": dumps(counts)}
        limit, exhausted = retry.failure_retry_limit, f"retries_exhausted:{cls}"
    if not retryable:
        return "failed", f"{cls}: not retryable", updates
    if n > limit:
        return "failed", exhausted, updates
    if not transient and retry.max_started_turns is not None and started_turns >= retry.max_started_turns:
        return "failed", "started_turn_limit_reached", updates
    if task.deadline_dt is not None and now >= task.deadline_dt:
        return "expired", "deadline passed before retry", updates
    delay = backoff_delay(n - 1, rng_value, base_s=retry.backoff_base_s, cap_s=retry.backoff_cap_s)
    updates.update({"retry_at": iso(now + timedelta(seconds=delay)), "waiting_since": iso(now),
                    "eligible_since": None, "eligible_wait_s": 0.0})
    return "queued", f"retry {n}/{limit} after {cls}", updates


def release_in_tx(
    store: Store, c: sqlite3.Connection, att: Rec, now: datetime, *, reason: str, task_state: str | None = None,
    failure: WorkloadFailure | None = None, transient: bool = False, rng_value: float = 0.0, expire: bool = False,
) -> str:
    """Release a definitely-unsent attempt: reservation released, attempt `released`, task transitioned.

    Plain release (no failure/transient/task_state) returns the task to the queue without a penalty.
    """
    sent_intent = att.phase == DISPATCHING
    store.cas("attempt", "attempt_id", att.attempt_id, {"phase": (PREPARED, DISPATCHING)},
              {"phase": RELEASED, "recovery_reason": None, "updated_at": iso(now),
               "diagnostics_json": dumps({**loads(att.diagnostics_json, {}), "release_reason": reason})})
    store.cas("ledger", "attempt_id", att.attempt_id, {"status": "reserved"},
              {"status": "released", "charged_bp": 0, "updated_at": iso(now),
               "evidence_json": dumps({"released": reason})})
    task = decode_task(Rec(c.execute("SELECT * FROM task WHERE task_id=?", (att.task_id,)).fetchone()))
    updates: dict[str, Any] = {}
    started = task.started_turns - (1 if sent_intent else 0)
    if sent_intent:
        updates["started_turns"] = max(0, started)
    if task_state is not None:
        state, why = task_state, reason
    elif expire:
        state, why = "expired", reason
    elif failure is not None:
        state, why, extra = _failure_outcome(task, failure.kind.value, failure.retryable, now, rng_value,
                                             transient=failure.kind is WorkloadFailureKind.TRANSIENT,
                                             started_turns=started)
        updates.update(extra)
    elif transient:
        state, why, extra = _failure_outcome(task, "transient_pre_launch", True, now, rng_value,
                                             transient=True, started_turns=started)
        why = f"{why}: {reason}"
        updates.update(extra)
    else:
        state, why = "queued", reason
    store.transition_task(c, task.task_id, state, why, now, expected_from="active", attempt_id=att.attempt_id,
                          updates=updates)
    return state


def release_attempt(store: Store, now: datetime, attempt_id: str, **kw: Any) -> str:
    with store.tx() as c:
        att = Rec(c.execute("SELECT * FROM attempt WHERE attempt_id=?", (attempt_id,)).fetchone())
        if att.phase not in (PREPARED, DISPATCHING):
            raise StateConflict(f"attempt is {att.phase!r}, cannot release")
        return release_in_tx(store, c, att, now, **kw)


def save_outcome(store: Store, now: datetime, attempt_id: str, saved: Mapping[str, Any]) -> None:
    """Persist the terminal state and validated result; move to `settling`."""
    with store.tx():
        store.cas("attempt", "attempt_id", attempt_id, {"phase": (DISPATCHING, RUNNING)}, {
            "phase": SETTLING, "terminal_status": saved["turn_status"], "terminal_at": iso(now),
            "result_json": dumps(saved), "settlement_state": "pending", "recovery_reason": None,
            "updated_at": iso(now), **({"turn_id": saved["turn_id"]} if saved.get("turn_id") else {})})


def mark_unsettled(store: Store, now: datetime, attempt_id: str, reason: str, evidence: Mapping[str, Any]) -> None:
    with store.tx() as c:
        att = Rec(c.execute("SELECT diagnostics_json FROM attempt WHERE attempt_id=?", (attempt_id,)).fetchone())
        diag = loads(att.diagnostics_json, {})
        diag["settlement"] = dict(evidence)
        store.cas("attempt", "attempt_id", attempt_id, {"phase": SETTLING, "settlement_state": "pending"},
                  {"settlement_state": "unsettled", "recovery_reason": reason, "diagnostics_json": dumps(diag),
                   "updated_at": iso(now)})


# ------------------------------------------------------------------- resolve


def _plan_task(task: Rec, att: Rec, saved: Mapping[str, Any] | None, now: datetime, rng_value: float,
               repeat_safe: bool, override: Mapping[str, Any] | None) -> tuple[str, str, dict]:
    cancel = bool(task.cancel_requested)
    retry = task.retry
    if saved is None:  # reconciled without a saved result: only the operator's evidence exists
        if cancel:
            return "cancelled", "cancel requested; attempt reconciled", {}
        status = (override or {}).get("terminal_status")
        updates: dict[str, Any] = {}
        if status == "not_dispatched":
            updates["started_turns"] = max(0, task.started_turns - 1)
        if (override or {}).get("reexecution_safe"):
            updates.update({"waiting_since": iso(now), "eligible_since": None, "eligible_wait_s": 0.0, "retry_at": None})
            return "queued", f"reconciled ({status}); operator confirmed re-execution is safe", updates
        updates["block_json"] = dumps({"required_action": "operator must confirm re-execution is safe",
                                       "attempt_id": att.attempt_id})
        return "blocked", f"reconciled ({status}); re-execution not confirmed safe", updates
    ts = saved["turn_status"]
    result = result_from_dict(saved.get("result"))
    failure = workload_failure_from_dict(saved.get("failure"))
    if ts == "completed" and result is not None and result.status is ResultStatus.COMPLETED:
        return "succeeded", "validated completion", {
            "checkpoint_json": dumps(result_to_dict(result)), "checkpoint_revision": task.checkpoint_revision + 1}
    if cancel:
        return "cancelled", "cancel requested; turn settled", {}
    if ts == "completed" and result is not None and result.status is ResultStatus.CHECKPOINTED:
        updates = {"checkpoint_json": dumps(result_to_dict(result)),
                   "checkpoint_revision": task.checkpoint_revision + 1}
        if retry.max_started_turns is not None and task.started_turns >= retry.max_started_turns:
            return "failed", "started_turn_limit_reached", updates
        if task.deadline_dt is not None and now >= task.deadline_dt:
            return "expired", "deadline passed; last checkpoint retained", updates
        updates.update({"retry_at": None, "waiting_since": iso(now), "eligible_since": None, "eligible_wait_s": 0.0})
        return "queued", "checkpoint continuation", updates
    if ts == "completed" and result is not None and result.status is ResultStatus.BLOCKED:
        return "blocked", "workload blocked", {
            "block_json": dumps({"summary": result.summary, "required_action": result.remaining_work})}
    if failure is not None:
        cls, retryable = failure.kind.value, failure.retryable
    else:
        cls, retryable = f"turn_{ts}", repeat_safe
    return _failure_outcome(task, cls, retryable, now, rng_value, transient=False, started_turns=task.started_turns)


def resolve_attempt(
    store: Store, now: datetime, attempt_id: str, charge: Charge, *, rng_value: float = 0.0, repeat_safe: bool = False,
    pre_commit: Callable[[], None] | None = None, override: Mapping[str, Any] | None = None,
    allowed_phases: tuple[str, ...] = (SETTLING,), operator: Mapping[str, Any] | None = None,
) -> Rec:
    """Ledger charge, attempt resolution and task transition in one transaction."""
    with store.tx() as c:
        att = Rec(c.execute("SELECT * FROM attempt WHERE attempt_id=?", (attempt_id,)).fetchone())
        if att.phase not in allowed_phases:
            raise StateConflict(f"attempt is {att.phase!r}, expected one of {allowed_phases}")
        task = decode_task(Rec(c.execute("SELECT * FROM task WHERE task_id=?", (att.task_id,)).fetchone()))
        saved = loads(att.result_json)
        state, why, updates = _plan_task(task, att, saved, now, rng_value, repeat_safe, override)
        led = Rec(c.execute("SELECT * FROM ledger WHERE attempt_id=?", (attempt_id,)).fetchone())
        store.cas("ledger", "attempt_id", attempt_id, {"status": "reserved"}, {
            "status": charge.status, "charged_bp": charge.charged_bp, "updated_at": iso(now),
            "evidence_json": dumps({**charge.evidence, "estimate_bp": led.reserved_bp})})
        store.cas("attempt", "attempt_id", attempt_id, {"phase": allowed_phases}, {
            "phase": RESOLVED, "settlement_state": charge.status, "recovery_reason": None, "updated_at": iso(now)})
        store.transition_task(c, task.task_id, state, why, now, expected_from="active", attempt_id=attempt_id,
                              updates=updates, detail={"charged_bp": charge.charged_bp, "ledger_status": charge.status})
        if operator is not None:
            store.operator_event(c, att.scope_id, now, operator["actor"], "reconcile", operator["reason"],
                                 attempt_id=attempt_id, evidence=operator["evidence"])
        if pre_commit is not None:
            pre_commit()
        return Rec(task_state=state, reason=why, charged_bp=charge.charged_bp)


# ----------------------------------------------------------------- reconcile

_TERMINAL_EVIDENCE = {"completed", "interrupted", "failed", "not_dispatched"}


def reconcile_attempt(
    store: Store, now: datetime, attempt_id: str, *, evidence: Mapping[str, Any], reason: str, actor: str,
    charged_bp: int | None = None, proof_of_zero: bool = False, conservative_charge_bp: int | None = None,
) -> Rec:
    """Operator reconciliation of an outstanding attempt with terminal outcome evidence.

    Exactly one of `charged_bp`, `proof_of_zero`, `conservative_charge_bp` must be given. It never
    clears the requirement for a fresh admission read: the next step still reads and validates quota.
    """
    modes = [charged_bp is not None, bool(proof_of_zero), conservative_charge_bp is not None]
    if sum(modes) != 1:
        raise ValueError("give exactly one of charged_bp, proof_of_zero, conservative_charge_bp")
    if not reason or not actor:
        raise ValueError("reason and actor are required")
    if not evidence or evidence.get("terminal_status") not in _TERMINAL_EVIDENCE:
        raise ValueError(f"evidence must include terminal_status in {sorted(_TERMINAL_EVIDENCE)}")
    att = store.get_attempt(attempt_id)
    if att.phase not in (DISPATCHING, RUNNING, SETTLING):
        raise StateConflict(f"attempt is {att.phase!r}; nothing to reconcile")
    led = store.require_ledger(attempt_id)
    if charged_bp is not None:
        mode, applied = "documented_charge", charged_bp
    elif proof_of_zero:
        mode, applied = "proof_of_zero", 0
    else:
        if conservative_charge_bp is None:
            raise ValueError("a charge decision is required: charged_bp, proof_of_zero or conservative_charge_bp")
        mode, applied = "conservative_charge", conservative_charge_bp
        if applied < led.reserved_bp:
            raise ValueError("a conservative charge must cover at least the reserved estimate")
    if isinstance(applied, bool) or not isinstance(applied, int) or applied < 0:
        raise ValueError("charge must be a non-negative integer bp")
    override = None if att.phase == SETTLING and att.result_json else dict(evidence)
    return resolve_attempt(
        store, now, attempt_id,
        Charge("reconciled", applied, {"mode": mode, "applied_bp": applied, "reason": reason, "actor": actor,
                                       "operator_evidence": dict(evidence)}),
        override=override, allowed_phases=(DISPATCHING, RUNNING, SETTLING),
        operator={"actor": actor, "reason": reason, "evidence": {"mode": mode, "estimate_bp": led.reserved_bp,
                                                                  "applied_bp": applied, **dict(evidence)}},
    )
