"""Phase 2: durable task queue (enqueue, dependencies, expiry, controls, snapshots).
Public: TaskQueue, TaskRequest, RetryPolicy. Imports only core, interfaces and epoch.
"""

from __future__ import annotations

import hashlib
import sqlite3
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Mapping, Sequence

from ..epoch import from_storage
from ..interfaces import Clock, Workload
from .policy import KICKSTART_PROJECT, DurableState, PolicyConfig, SliceSpec, TaskCandidate, local_day
from .store import (
    PREPARED,
    TERMINAL_TASK_STATES,
    UNSUCCESSFUL_TERMINAL,
    IdempotencyConflict,
    InvalidTask,
    Rec,
    StateConflict,
    Store,
    dumps,
    iso,
    loads,
    parse_dt,
    req_dt,
)


@dataclass(frozen=True)
class RetryPolicy:
    failure_retry_limit: int = 2  # retries per failure class
    transient_retry_limit: int = 2  # definite transient pre-launch failures
    max_started_turns: int | None = None
    backoff_base_s: float = 30.0
    backoff_cap_s: float = 3600.0

    def __post_init__(self) -> None:
        if self.failure_retry_limit < 0 or self.transient_retry_limit < 0:
            raise ValueError("retry limits must be finite and non-negative")
        if self.max_started_turns is not None and self.max_started_turns < 1:
            raise ValueError("max_started_turns must be positive")
        if not 0 < self.backoff_base_s <= self.backoff_cap_s:
            raise ValueError("invalid backoff")


@dataclass(frozen=True)
class TaskRequest:
    project_id: str
    idempotency_key: str
    workload_kind: str
    workload_version: int
    payload: Mapping[str, Any]
    slices: Sequence[SliceSpec]
    priority: int = 0
    runnable_at: datetime | None = None
    deadline: datetime | None = None
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    dependencies: Sequence[str] = ()
    scope_id: str = "default"
    task_id: str | None = None  # optional explicit id; not part of the immutable request identity


def _slices_to_json(slices: Sequence[SliceSpec]) -> list[dict]:
    return [{"name": s.name, "estimates_bp": dict(s.estimates_bp)} for s in slices]


def slices_from_json(data: list[dict]) -> list[SliceSpec]:
    return [SliceSpec(d["name"], d["estimates_bp"]) for d in data]


def request_hash(req: TaskRequest) -> str:
    body = {
        "scope": req.scope_id,
        "kind": req.workload_kind,
        "version": req.workload_version,
        "payload": req.payload,
        "slices": _slices_to_json(req.slices),
        "priority": req.priority,
        "runnable_at": iso(req.runnable_at),
        "deadline": iso(req.deadline),
        "retry": asdict(req.retry),
        "dependencies": sorted(req.dependencies),
    }
    return hashlib.sha256(dumps(body).encode()).hexdigest()


def decode_task(row: Rec) -> Rec:
    t = Rec(row)
    t["payload"] = loads(row.payload_json)
    t["slices"] = slices_from_json(loads(row.slices_json))
    t["retry"] = RetryPolicy(**loads(row.retry_json))
    t["checkpoint"] = loads(row.checkpoint_json)
    t["failure_counts"] = loads(row.failure_counts_json, {})
    t["block"] = loads(row.block_json)
    t["deadline_dt"] = parse_dt(row.deadline)
    t["retry_at_dt"] = parse_dt(row.retry_at)
    return t


class TaskQueue:
    def __init__(self, store: Store, clock: Clock) -> None:
        self.store = store
        self.clock = clock

    # ------------------------------------------------------------- enqueue
    def enqueue(self, req: TaskRequest, *, workloads: Mapping[tuple[str, int], Workload] | None = None) -> Rec:
        if not req.project_id or not req.idempotency_key:
            raise InvalidTask("project_id and idempotency_key are required")
        if not req.slices:
            raise InvalidTask("a task needs at least one slice")
        if isinstance(req.priority, bool) or not isinstance(req.priority, int) or not 0 <= req.priority <= 99:
            raise InvalidTask("priority must be an int in [0, 99]")
        names = [s.name for s in req.slices]
        if len(set(names)) != len(names):
            raise InvalidTask("slice names must be distinct")
        if workloads is not None:
            wl = workloads.get((req.workload_kind, req.workload_version))
            if wl is None:
                raise InvalidTask(f"unknown workload {req.workload_kind!r} v{req.workload_version}")
            failure = wl.validate_input(req.payload)
            if failure is not None:
                raise InvalidTask(f"invalid payload: {failure.detail}")
        digest = request_hash(req)
        now = self.clock.now()
        with self.store.tx() as c:
            existing = c.execute(
                "SELECT * FROM task WHERE project_id=? AND idempotency_key=?", (req.project_id, req.idempotency_key)
            ).fetchone()
            if existing is not None:
                if existing["request_hash"] == digest:
                    return self.get_task(existing["task_id"], _conn=c)
                raise IdempotencyConflict(
                    f"idempotency key {req.idempotency_key!r} already used with a different request"
                )
            task_id = req.task_id or uuid.uuid4().hex
            deps = sorted(set(req.dependencies))
            if task_id in deps:
                raise InvalidTask("a task cannot depend on itself")
            for dep in deps:
                if c.execute("SELECT 1 FROM task WHERE task_id=?", (dep,)).fetchone() is None:
                    raise InvalidTask(f"unknown prerequisite {dep!r}")
            if c.execute("SELECT 1 FROM task WHERE task_id=?", (task_id,)).fetchone() is not None:
                raise InvalidTask(f"task id {task_id!r} already exists")
            if self._reaches(c, deps, task_id):
                raise InvalidTask("dependency cycle")
            runnable = req.runnable_at or now
            c.execute(
                "INSERT INTO task (task_id, scope_id, project_id, idempotency_key, request_hash, workload_kind,"
                " workload_version, payload_json, slices_json, priority, created_at, runnable_at, deadline, retry_json,"
                " state, waiting_since, queued_at, updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?)",
                (task_id, req.scope_id, req.project_id, req.idempotency_key, digest, req.workload_kind,
                 req.workload_version, dumps(req.payload), dumps(_slices_to_json(req.slices)), req.priority,
                 iso(now), iso(runnable), iso(req.deadline), dumps(asdict(req.retry)), iso(runnable), iso(now), iso(now)),
            )
            for dep in deps:
                c.execute("INSERT INTO dependency VALUES (?,?)", (task_id, dep))
            c.execute(
                "INSERT INTO task_transition (task_id, at, from_state, to_state, reason) VALUES (?,?,NULL,'queued','enqueued')",
                (task_id, iso(now)),
            )
            self._sweep_tx(c, req.scope_id, now)
            return self.get_task(task_id, _conn=c)

    @staticmethod
    def _reaches(c: sqlite3.Connection, starts: Sequence[str], target: str) -> bool:
        seen: set[str] = set()
        stack = list(starts)
        while stack:
            node = stack.pop()
            if node == target:
                return True
            if node in seen:
                continue
            seen.add(node)
            stack += [r["prerequisite_id"] for r in c.execute(
                "SELECT prerequisite_id FROM dependency WHERE task_id=?", (node,))]
        return False

    # --------------------------------------------------------------- reads
    def get_task(self, task_id: str, *, _conn: sqlite3.Connection | None = None) -> Rec:
        if _conn is not None:
            row = _conn.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
            row = Rec(row) if row is not None else None
        else:
            row = self.store.one("SELECT * FROM task WHERE task_id=?", (task_id,))
        if row is None:
            raise KeyError(task_id)
        return decode_task(row)

    def transitions(self, task_id: str) -> list[Rec]:
        return self.store.all("SELECT * FROM task_transition WHERE task_id=? ORDER BY id", (task_id,))

    def prerequisites(self, task_id: str) -> list[Rec]:
        return self.store.all(
            "SELECT t.* FROM dependency d JOIN task t ON t.task_id=d.prerequisite_id WHERE d.task_id=?", (task_id,))

    def attempts(self, task_id: str) -> list[Rec]:
        return self.store.all("SELECT * FROM attempt WHERE task_id=? ORDER BY ordinal", (task_id,))

    # --------------------------------------------------------------- sweep
    def sweep(self, scope_id: str, now: datetime | None = None) -> None:
        now = now or self.clock.now()
        with self.store.tx() as c:
            self._sweep_tx(c, scope_id, now)

    def _sweep_tx(self, c: sqlite3.Connection, scope_id: str, now: datetime) -> None:
        """Expire, block on failed prerequisites, and keep eligible-wait accounting current."""
        st = self.store
        rows = c.execute("SELECT * FROM task WHERE scope_id=? AND state IN ('queued','blocked')", (scope_id,)).fetchall()
        for row in rows:
            t = Rec(row)
            deadline = parse_dt(t.deadline)
            if deadline is not None and deadline <= now:
                st.transition_task(c, t.task_id, "expired", "deadline passed before start", now,
                                   expected_from=("queued", "blocked"),
                                   updates={"eligible_since": None, "eligible_wait_s": self._folded(t, now)})
                continue
            if t.state != "queued":
                continue
            prereqs = c.execute(
                "SELECT p.task_id, p.state, p.finished_at FROM dependency d JOIN task p ON p.task_id=d.prerequisite_id"
                " WHERE d.task_id=?", (t.task_id,)).fetchall()
            bad = [p for p in prereqs if p["state"] in UNSUCCESSFUL_TERMINAL]
            if bad:
                b = sorted(bad, key=lambda p: p["task_id"])[0]
                st.transition_task(
                    c, t.task_id, "blocked", f"prerequisite {b['task_id']} ended {b['state']}", now,
                    expected_from="queued",
                    updates={"eligible_since": None, "eligible_wait_s": self._folded(t, now),
                             "block_json": dumps({"prerequisite_id": b["task_id"], "outcome": b["state"]})})
                continue
            satisfied = all(p["state"] == "succeeded" for p in prereqs)
            gate = max(req_dt(t.runnable_at), parse_dt(t.retry_at) or req_dt(t.runnable_at))
            eligible = satisfied and gate <= now
            if eligible and t.eligible_since is None:
                start = max([gate, req_dt(t.queued_at)] + [req_dt(p["finished_at"]) for p in prereqs])
                c.execute("UPDATE task SET eligible_since=? WHERE task_id=?", (iso(min(start, now)), t.task_id))
            elif not eligible and t.eligible_since is not None:
                c.execute("UPDATE task SET eligible_since=NULL, eligible_wait_s=? WHERE task_id=?",
                          (self._folded(t, now), t.task_id))

    @staticmethod
    def _folded(t: Rec, now: datetime) -> float:
        wait = float(t.eligible_wait_s)
        since = parse_dt(t.eligible_since)
        if since is not None and now > since:
            wait += (now - since).total_seconds()
        return wait

    # ----------------------------------------------------------- snapshots
    def candidates(self, scope_id: str) -> list[TaskCandidate]:
        out: list[TaskCandidate] = []
        for row in self.store.all("SELECT * FROM task WHERE scope_id=? AND state='queued' AND project_id<>? ORDER BY task_id",
                (scope_id, KICKSTART_PROJECT)):
            t = decode_task(row)
            deps = self.prerequisites(t.task_id)
            gate = max(req_dt(t.runnable_at), parse_dt(t.retry_at) or req_dt(t.runnable_at))
            out.append(TaskCandidate(
                task_id=t.task_id,
                base_priority=t.priority,
                waiting_since=req_dt(t.waiting_since),
                slices=t.slices,
                eligible_wait_s=float(t.eligible_wait_s),
                eligible_since=parse_dt(t.eligible_since),
                dependencies_satisfied=all(p.state == "succeeded" for p in deps),
                retry_at=gate,
                expires_at=t.deadline_dt,
            ))
        return out

    def durable_state(self, scope_id: str, config: PolicyConfig, now: datetime) -> DurableState:
        scope = self.store.get_scope(scope_id)
        day = local_day(config, now)
        charged, reserved = self.store.ledger_totals(scope_id, day)
        outstanding = self.store.outstanding_attempt(scope_id)
        kick = self.store.kickstart_row(scope_id)
        return DurableState(
            stopped=bool(scope.stopped),
            paused=bool(scope.paused),
            outstanding_attempt_id=outstanding.attempt_id if outstanding else None,
            scope_verified=bool(scope.verified),
            provider_retry_until=self.store.provider_retry_until(scope_id, now),
            charged_bp=charged,
            reserved_bp=reserved,
            ledger_day=day,
            consecutive_read_failures=int(scope.consecutive_read_failures),
            kickstart_fired=bool(kick and kick.fired),
            kickstart_attempts=int(kick.attempts) if kick else 0,
            kickstart_finished_at=parse_dt(kick.finished_at) if kick else None,
            kickstart_period=from_storage(kick.period) if kick else None,
        )

    # ------------------------------------------------------------ controls
    def set_paused(self, scope_id: str, paused: bool, actor: str, reason: str) -> None:
        self._set_flag(scope_id, "paused", paused, actor, reason)

    def set_stopped(self, scope_id: str, stopped: bool, actor: str, reason: str) -> None:
        self._set_flag(scope_id, "stopped", stopped, actor, reason)

    def _set_flag(self, scope_id: str, flag: str, value: bool, actor: str, reason: str) -> None:
        now = self.clock.now()
        with self.store.tx() as c:
            c.execute(f"UPDATE scope SET {flag}=?, updated_at=? WHERE scope_id=?", (int(value), iso(now), scope_id))
            self.store.operator_event(c, scope_id, now, actor, f"{flag}={int(value)}", reason)

    def cancel(self, task_id: str, actor: str, reason: str) -> str:
        """Cancel a task. Returns the resulting task state.

        queued/blocked: cancelled now. Active with a `prepared` attempt (before the dispatch
        intent): the attempt is released and the task cancelled, preventing launch. Active after
        the dispatch intent: `cancel_requested` is recorded; the worker interrupts the turn and
        the task becomes `cancelled` after settlement unless verified completion wins the race.
        """
        now = self.clock.now()
        with self.store.tx() as c:
            row = c.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                raise KeyError(task_id)
            t = Rec(row)
            self.store.operator_event(c, t.scope_id, now, actor, "cancel", reason, evidence={"task_id": task_id})
            if t.state in TERMINAL_TASK_STATES:
                return t.state
            if t.state in ("queued", "blocked"):
                self.store.transition_task(c, task_id, "cancelled", f"cancelled: {reason}", now,
                                           expected_from=("queued", "blocked"))
                return "cancelled"
            att = c.execute(
                "SELECT * FROM attempt WHERE task_id=? AND phase NOT IN ('resolved','released')", (task_id,)
            ).fetchone()
            if att is not None and att["phase"] == PREPARED:
                from .lifecycle import release_in_tx  # local import: lifecycle depends on this module

                release_in_tx(self.store, c, Rec(att), now, reason=f"cancelled before dispatch intent: {reason}",
                              task_state="cancelled")
                return "cancelled"
            c.execute("UPDATE task SET cancel_requested=1, updated_at=? WHERE task_id=?", (iso(now), task_id))
            return "active"

    def unblock(self, task_id: str, actor: str, reason: str) -> None:
        now = self.clock.now()
        with self.store.tx() as c:
            t = Rec(c.execute("SELECT * FROM task WHERE task_id=?", (task_id,)).fetchone())
            self.store.transition_task(
                c, task_id, "queued", f"unblocked by {actor}: {reason}", now, expected_from="blocked",
                updates={"block_json": None, "waiting_since": iso(now), "eligible_since": None, "eligible_wait_s": 0.0})
            self.store.operator_event(c, t.scope_id, now, actor, "unblock", reason, evidence={"task_id": task_id})


__all__ = ["RetryPolicy", "TaskRequest", "TaskQueue", "StateConflict", "request_hash", "slices_from_json", "timedelta"]
