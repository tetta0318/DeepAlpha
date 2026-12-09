"""Scriptable fakes (quota reader, executor, workload, crash injection) on an injected `FakeClock`.

Nothing sleeps and nothing touches the network. Depends on interfaces only; the only home of fakes.
Public: FakeQuotaReader, FakeExecutor, FakeWorkload, CrashAt. Imports sim and interfaces (never the store, codex or ops).
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Callable, Mapping

from ..epoch import EpochId
from ..interfaces import (
    DispatchOutcome,
    DispatchResult,
    ExecutorHandle,
    FakeClock,
    QuotaObservation,
    QuotaReadFailure,
    QuotaReadResult,
    ResultStatus,
    TurnContext,
    TurnRequest,
    TurnState,
    TurnStatus,
    WindowReading,
    WorkloadFailure,
    WorkloadFailureKind,
    WorkloadResult,
    percent_to_bp_ceil,
)


class SimulatedCrash(BaseException):
    """Raised by a crash hook to emulate a kill; deliberately not an Exception."""


class CrashAt:
    """crash_hook that raises SimulatedCrash once at the named point."""

    def __init__(self, point: str, action: Callable[[], None] | None = None) -> None:
        self.point, self.action, self.fired = point, action, False
        self.seen: list[str] = []

    def __call__(self, point: str) -> None:
        self.seen.append(point)
        if point == self.point and not self.fired:
            self.fired = True
            if self.action is not None:
                self.action()
            else:
                raise SimulatedCrash(point)


class FakeQuotaReader:
    """Scriptable reader. Usage added via `add_usage` becomes visible at `visible_at`."""

    def __init__(self, clock: FakeClock, scope_id: str = "default", mapping_revision: str = "1", *,
                 short: Decimal | int = 0, weekly: Decimal | int = 0) -> None:
        self.clock, self.scope_id, self.mapping_revision = clock, scope_id, mapping_revision
        self.base = {"short": Decimal(short), "weekly": Decimal(weekly)}
        self.events: list[tuple[datetime, str, Decimal]] = []
        self.resets = {"short": clock.now() + timedelta(hours=3), "weekly": clock.now() + timedelta(days=5)}
        self.epoch_tag = {"short": "s1", "weekly": "w1"}
        self.script: deque[Any] = deque()
        self.pre_read: list[Callable[[], None]] = []
        self.read_count = 0

    def add_usage(self, percent: Decimal | int, visible_at: datetime | None = None, keys=("short", "weekly")) -> None:
        for k in keys:
            self.events.append((visible_at or self.clock.now(), k, Decimal(percent)))

    def used(self, key: str) -> Decimal:
        now = self.clock.now()
        return self.base[key] + sum((p for at, k, p in self.events if k == key and at <= now), Decimal(0))

    def reset_weekly(self, tag: str = "w2", used: Decimal | int = 0) -> None:
        self.events = [e for e in self.events if e[1] != "weekly"]
        self.base["weekly"], self.epoch_tag["weekly"] = Decimal(used), tag
        self.resets["weekly"] = self.clock.now() + timedelta(days=7)

    def fail_next(self, failure: QuotaReadFailure, times: int = 1) -> None:
        self.script.extend([failure] * times)

    def read(self, scope_id: str, mapping_revision: str) -> QuotaReadResult:
        self.read_count += 1
        for hook in self.pre_read:
            hook()
        if self.script:
            item = self.script.popleft()
            return item() if callable(item) else item
        now = self.clock.now()
        wins = {}
        for key in ("short", "weekly"):
            pct = self.used(key)
            wins[key] = WindowReading(
                key=key, used_percent=pct, used_bp=percent_to_bp_ceil(pct), resets_at=self.resets[key],
                duration_mins=300 if key == "short" else 10080,
                epoch_id=EpochId("codex", 300 if key == "short" else 10080, int(self.resets[key].timestamp())))
        return QuotaObservation(
            observation_id=f"obs-{self.read_count}-{now.isoformat()}", scope_id=self.scope_id,
            mapping_revision=self.mapping_revision, requested_at=now, received_at=now,
            requested_mono=self.clock.monotonic(), received_mono=self.clock.monotonic(), windows=wins)


@dataclass
class FakeTurn:
    turn_id: str
    attempt_id: str
    started_at: datetime
    finish_at: datetime
    final_status: TurnStatus
    output: Any
    interrupted_at: datetime | None = None
    usage_applied: bool = False


class FakeExecutor:
    """Scriptable executor. `dispatch_script` items: accepted, rejected, unsent,
    unknown_started (turn runs, outcome unknown), unknown_not_started."""

    def __init__(self, clock: FakeClock, quota: FakeQuotaReader | None = None, *, turn_duration_s: float = 30.0,
                 usage_percent: Decimal | int = 1, reflection_delay_s: float = 0.0, output: Any = None) -> None:
        self.clock, self.quota = clock, quota
        self.turn_duration_s, self.usage_percent, self.reflection_delay_s = turn_duration_s, Decimal(usage_percent), reflection_delay_s
        self.output = {"ok": True} if output is None else output
        self.dispatch_script: deque[str] = deque()
        self.final_statuses: deque[TurnStatus] = deque()
        self.turns: dict[str, FakeTurn] = {}
        self.dispatch_count = 0
        self.interrupt_count = 0
        self.prepare_count = 0
        self.prepare_error: Exception | None = None
        if quota is not None:
            quota.pre_read.append(self.apply_usage)

    def prepare(self, attempt_id: str, workspace: str, thread_id: str | None) -> ExecutorHandle:
        self.prepare_count += 1
        if self.prepare_error is not None:
            raise self.prepare_error
        return ExecutorHandle(attempt_id, thread_id or f"thread-{attempt_id[:8]}", workspace)

    def _start(self, attempt_id: str) -> FakeTurn:
        now = self.clock.now()
        status = self.final_statuses.popleft() if self.final_statuses else TurnStatus.COMPLETED
        turn = FakeTurn(f"turn-{len(self.turns) + 1}", attempt_id, now, now + timedelta(seconds=self.turn_duration_s),
                        status, self.output)
        self.turns[turn.turn_id] = turn
        return turn

    def dispatch(self, handle: ExecutorHandle, request: TurnRequest) -> DispatchResult:
        self.dispatch_count += 1
        kind = self.dispatch_script.popleft() if self.dispatch_script else "accepted"
        if kind == "accepted":
            return DispatchResult(DispatchOutcome.ACCEPTED, self._start(handle.attempt_id).turn_id)
        if kind == "rejected":
            return DispatchResult(DispatchOutcome.REJECTED, detail="rejected")
        if kind == "unsent":
            return DispatchResult(DispatchOutcome.UNSENT, detail="unsent")
        if kind == "unknown_started":
            self._start(handle.attempt_id)
        return DispatchResult(DispatchOutcome.UNKNOWN, detail=kind)

    def _find(self, handle: ExecutorHandle, turn_id: str | None) -> FakeTurn | None:
        if turn_id is not None:
            return self.turns.get(turn_id)
        return next((t for t in self.turns.values() if t.attempt_id == handle.attempt_id), None)

    def apply_usage(self) -> None:
        if self.quota is None:
            return
        now = self.clock.now()
        for t in self.turns.values():
            if t.usage_applied:
                continue
            end = t.interrupted_at or t.finish_at
            if now >= end:
                t.usage_applied = True
                frac = Decimal(1) if t.interrupted_at is None else Decimal(
                    str(min(1.0, (end - t.started_at).total_seconds() / self.turn_duration_s)))
                self.quota.add_usage(self.usage_percent * frac, end + timedelta(seconds=self.reflection_delay_s))

    def inspect(self, handle: ExecutorHandle, turn_id: str | None) -> TurnState:
        self.apply_usage()
        t = self._find(handle, turn_id)
        if t is None:
            return TurnState(TurnStatus.NOT_FOUND, turn_id)
        if t.interrupted_at is not None:
            return TurnState(TurnStatus.INTERRUPTED, t.turn_id)
        if self.clock.now() >= t.finish_at:
            return TurnState(t.final_status, t.turn_id, output=t.output)
        return TurnState(TurnStatus.RUNNING, t.turn_id)

    def interrupt(self, handle: ExecutorHandle, turn_id: str) -> None:
        self.interrupt_count += 1
        t = self.turns[turn_id]
        if t.interrupted_at is None and self.clock.now() < t.finish_at:
            t.interrupted_at = self.clock.now()


class FakeWorkload:
    """Behaviours consumed per validated turn (last one repeats): complete, checkpoint, block, invalid, no_progress."""

    version = 1

    def __init__(self, kind: str = "fake", script: list[str] | None = None, *, repeat_safe: bool = True) -> None:
        self.kind = kind
        self.script = deque(script or ["complete"])
        self.repeat_safe = repeat_safe
        self.prepare_failures: deque[WorkloadFailure] = deque()

    def validate_input(self, payload: Mapping[str, Any]) -> WorkloadFailure | None:
        if not isinstance(payload, Mapping):
            return WorkloadFailure(WorkloadFailureKind.INVALID_INPUT, "payload must be an object")
        return None

    def prepare_context(self, task_id, attempt_id, payload, slice_name, checkpoint):
        if self.prepare_failures:
            return self.prepare_failures.popleft()
        return TurnContext(f"/tmp/fake-ws/{task_id}", f"work on {task_id} ({slice_name})", {"model": "fake"})

    def validate_result(self, task_id, attempt_id, payload, checkpoint, output):
        mode = self.script[0] if len(self.script) == 1 else self.script.popleft()
        prev = int(checkpoint.progress_marker.split("-")[1]) if checkpoint and checkpoint.progress_marker else 0
        if mode == "complete":
            return WorkloadResult(ResultStatus.COMPLETED, "done")
        if mode == "checkpoint":
            return WorkloadResult(ResultStatus.CHECKPOINTED, "partial", progress_marker=f"step-{prev + 1}",
                                  remaining_work="more")
        if mode == "no_progress":
            return WorkloadResult(ResultStatus.CHECKPOINTED, "stuck", progress_marker=f"step-{prev}")
        if mode == "block":
            return WorkloadResult(ResultStatus.BLOCKED, "needs a human", remaining_work="approve the thing")
        return WorkloadFailure(WorkloadFailureKind.INVALID_OUTPUT, "bad output", retryable=True)
