"""Phase 2: single-scope execution engine (claim, dispatch, monitor, settle, resolve, recover).

`Worker.step()` is one evaluation. Outstanding work is always handled first (crash recovery and
normal progress share one code path keyed on the attempt phase); only when nothing is outstanding
does it decide, maybe read quota, and claim and run one attempt to settlement.

Crash-hook points (see `crash_hook`): `before_claim`, `before_claim_commit`, `after_claim_commit`,
`after_prepare`, `before_dispatch_intent`, `after_dispatch_intent`, `after_executor_dispatch`,
`after_result_save`, `before_resolve_commit`.
Public: Worker, WorkerConfig, StepResult. Imports core, interfaces and epoch only.
"""

from __future__ import annotations

import enum
import random
import time
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Callable, Mapping, cast

from . import lifecycle
from ..epoch import to_storage
from ..interfaces import (
    Clock,
    DispatchOutcome,
    DispatchResult,
    Executor,
    QuotaFailureKind,
    QuotaObservation,
    QuotaReadFailure,
    QuotaReader,
    ResultStatus,
    TurnRequest,
    TurnState,
    TurnStatus,
    Workload,
    WorkloadFailure,
    WorkloadFailureKind,
    WorkloadResult,
)
from .lifecycle import Charge, handle_from_dict, result_from_dict, result_to_dict, workload_failure_to_dict
from .lock import ExclusiveLock
from .policy import (
    KICKSTART_KIND,
    KICKSTART_PROJECT,
    SHORT_KEY,
    Action,
    Decision,
    MonitorAction,
    PolicyConfig,
    kickstart_slice,
    monitor_observation_valid,
    decide,
    local_day,
    monitor,
    revalidate_claim,
    short_idle,
    turn_deadline_cap,
)
from .recovery import RecoveryReason
from .settlement import SettlementConfig, Verdict, evaluate, finalize_at_deadline
from .store import DISPATCHING, PREPARED, RUNNING, StateConflict, Store, iso, loads, req_dt
from .taskqueue import RetryPolicy, TaskQueue, TaskRequest

_TERMINAL_TURN = (TurnStatus.COMPLETED, TurnStatus.INTERRUPTED, TurnStatus.FAILED)


class StepKind(str, enum.Enum):
    WAIT = "wait"  # nothing to start now; see decision.next_check_at
    REFUSE = "refuse"  # hard control (paused, stopped, outstanding...) prevents dispatch
    RESOLVED = "resolved"  # an attempt reached settlement and was resolved
    RELEASED = "released"  # an attempt was released without model work
    OUTSTANDING = "outstanding"  # an attempt stays outstanding (needs reconcile or time)
    CONFLICT = "conflict"  # a compare-and-set lost a race; re-evaluate


@dataclass(frozen=True)
class StepResult:
    kind: StepKind
    decision: Decision | None = None
    attempt_id: str | None = None
    task_id: str | None = None
    task_state: str | None = None
    reasons: tuple[str, ...] = ()
    next_check_at: datetime | None = None
    charged_bp: int | None = None


@dataclass(frozen=True)
class WorkerConfig:
    turn_timeout_s: float = 3600.0
    dispatch_timeout_s: float = 60.0
    poll_interval_s: float = 5.0  # inspect cadence while a turn runs
    interrupt_grace_s: float = 60.0  # wait for terminal evidence after requesting interruption
    max_run_once_steps: int = 1000


class Worker:
    def __init__(
        self, store: Store, scope_id: str, config: PolicyConfig, reader: QuotaReader, executor: Executor,
        workloads: Mapping[tuple[str, int], Workload], clock: Clock, *,
        settlement: SettlementConfig | None = None, rng: Any = None,
        crash_hook: Callable[[str], None] | None = None, worker_config: WorkerConfig | None = None,
        sleep: Callable[[float], None] | None = None, on_resolved: Callable[[str], None] | None = None,
    ) -> None:
        if config.scope_id != scope_id:
            raise ValueError("policy config scope_id must match the worker scope")
        self.lock = ExclusiveLock(store.path).acquire()  # fails fast with LockHeldError
        try:
            self.store, self.scope_id, self.config = store, scope_id, config
            self.reader, self.executor, self.workloads, self.clock = reader, executor, dict(workloads), clock
            self.settlement = settlement or SettlementConfig()
            self.wcfg = worker_config or WorkerConfig()
            self.rng = rng or random.Random()
            self.crash_hook = crash_hook
            self.on_resolved = on_resolved  # called with the attempt id after each resolution; never raises
            self.sleep = sleep or (clock.advance if hasattr(clock, "advance") else time.sleep)  # type: ignore[attr-defined]
            self.queue = TaskQueue(store, clock)
            store.ensure_scope(scope_id, config.revision, clock.now())
        except BaseException:
            self.lock.release()
            raise

    # ------------------------------------------------------------ plumbing
    def close(self) -> None:
        self.lock.release()

    def __enter__(self) -> "Worker":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _hook(self, point: str) -> None:
        if self.crash_hook is not None:
            self.crash_hook(point)

    def _rng(self) -> float:
        return float(self.rng.random())

    def reconcile(self, attempt_id: str, *, evidence: Mapping[str, Any], reason: str, actor: str,
                  charged_bp: int | None = None, proof_of_zero: bool = False,
                  conservative_charge_bp: int | None = None) -> Mapping[str, Any]:
        return lifecycle.reconcile_attempt(
            self.store, self.clock.now(), attempt_id, evidence=evidence, reason=reason, actor=actor,
            charged_bp=charged_bp, proof_of_zero=proof_of_zero, conservative_charge_bp=conservative_charge_bp)

    # --------------------------------------------------------------- steps
    def run_once(self) -> StepResult:
        """Step until nothing more can be done now (reevaluate immediately after each settlement)."""
        result = self.step()
        for _ in range(self.wcfg.max_run_once_steps):
            if result.kind not in (StepKind.RESOLVED, StepKind.RELEASED, StepKind.CONFLICT):
                break
            result = self.step()
        return result

    def step(self) -> StepResult:
        try:
            outstanding = self.store.outstanding_attempt(self.scope_id)
            if outstanding is not None:
                return self._handle_outstanding(outstanding)
            return self._evaluate_and_run()
        except StateConflict as exc:
            return StepResult(StepKind.CONFLICT, reasons=(str(exc),))

    def _evaluate_and_run(self) -> StepResult:
        now = self.clock.now()
        self.queue.sweep(self.scope_id, now)
        cands = self.queue.candidates(self.scope_id)
        state = self.queue.durable_state(self.scope_id, self.config, now)
        d = decide(self.config, state, cands, None, now, self.clock.monotonic(), rng_value=self._rng())
        obs: QuotaObservation | QuotaReadFailure | None = None
        if d.action is Action.READ_QUOTA:
            obs = self._read_quota()
            now = self.clock.now()
            state = self.queue.durable_state(self.scope_id, self.config, now)
            d = decide(self.config, state, cands, obs, now, self.clock.monotonic(), rng_value=self._rng())
        self.store.record_decision(self.scope_id, now, d, self._decision_detail(d, cands, obs, now))
        if d.action is not Action.DISPATCH:
            kind = StepKind.REFUSE if d.action is Action.REFUSE else StepKind.WAIT
            return StepResult(kind, decision=d, reasons=tuple(r.value for r in d.reasons),
                              next_check_at=d.next_check_at)
        assert isinstance(obs, QuotaObservation)
        if d.kickstart and d.task_id is None:  # the built-in turn: an internal task exists only from here on
            task = self._enqueue_kickstart(obs)
            if task is None:
                return StepResult(StepKind.WAIT, decision=d, reasons=("no workload registered",),
                                  next_check_at=d.next_check_at)
            d = replace(d, task_id=task.task_id)
        return self._claim_and_run(d, obs)

    def _enqueue_kickstart(self, obs: QuotaObservation):
        """Create the internal `window-kickstart` task (reserved project, one idempotency key per kickstart)."""
        if (KICKSTART_KIND, 1) not in self.workloads:
            return None
        for row in self.store.all("SELECT task_id FROM task WHERE scope_id=? AND project_id=?"
                                  " AND state IN ('queued','blocked')", (self.scope_id, KICKSTART_PROJECT)):
            self.queue.cancel(row.task_id, "scheduler", "orphaned kickstart task")  # crash between enqueue and claim
        short = obs.windows.get(SHORT_KEY)
        idle = iso(short.resets_at) if short is not None and short.resets_at is not None else "idle"
        count = self.store.one("SELECT COUNT(*) AS n FROM task WHERE scope_id=? AND project_id=?",
                               (self.scope_id, KICKSTART_PROJECT))
        assert count is not None
        n = count.n
        request = TaskRequest(
            project_id=KICKSTART_PROJECT, idempotency_key=f"kickstart:{idle}:{n + 1}", workload_kind=KICKSTART_KIND,
            workload_version=1, payload={}, slices=[kickstart_slice(self.config)], priority=99,
            retry=RetryPolicy(failure_retry_limit=0, transient_retry_limit=0, max_started_turns=1),
            scope_id=self.scope_id)
        return self.queue.enqueue(request, workloads=self.workloads)

    @staticmethod
    def _decision_detail(d: Decision, cands: list[Any], obs: Any, now: datetime) -> dict[str, Any]:
        """Evidence kept with each decision for status and utilization metrics (Phase 4)."""
        runnable = [c for c in cands if c.dependencies_satisfied and (c.retry_at is None or c.retry_at <= now)
                    and (c.expires_at is None or c.expires_at > now)]
        detail: dict[str, Any] = {
            "queued": len(cands), "runnable": len(runnable),
            "blocking_windows": list(d.blocking_windows),
            "task_blocks": {t: [r.value for r in rs] for t, rs in d.task_blocks.items()},
            "never_fit": list(d.never_fit_task_ids),
        }
        if isinstance(obs, QuotaObservation):
            detail["observation"] = {"id": obs.observation_id, "received_at": iso(obs.received_at), "windows": {
                k: {"used_bp": w.used_bp, "resets_at": iso(w.resets_at), "epoch_id": to_storage(w.epoch_id)}
                for k, w in obs.windows.items()}}
        elif obs is not None:
            detail["failure"] = {"kind": obs.kind.value, "received_at": iso(obs.received_at)}
        return detail

    def _read_quota(self) -> QuotaObservation | QuotaReadFailure:
        started = self.clock.now()
        try:
            result = self.reader.read(self.config.scope_id, self.config.mapping_revision)
        except Exception as exc:  # reader bug or transport error: a typed failure, never a zero reading
            result = QuotaReadFailure(QuotaFailureKind.TRANSPORT, self.config.scope_id, started, self.clock.now(),
                                      detail=type(exc).__name__)
        self.store.save_observation(self.scope_id, result)
        ok = isinstance(result, QuotaObservation)
        self.store.note_read(self.scope_id, ok, self.clock.now())
        if isinstance(result, QuotaObservation) and self.config.kickstart:
            short = result.windows.get(SHORT_KEY)
            if short is not None and short.state.value == "active" and not short_idle(short, result):
                self.store.clear_kickstart(self.scope_id, self.clock.now())  # the short window runs again
        if isinstance(result, QuotaReadFailure) and result.retry_at is not None:
            self.store.set_provider_retry(self.scope_id, "quota_read", result.retry_at, self.clock.now())
        return result

    # --------------------------------------------------------------- claim
    def _claim_and_run(self, d: Decision, obs: QuotaObservation) -> StepResult:
        assert d.task_id is not None and d.slice_name is not None and d.estimates_bp is not None  # a dispatch
        task = self.queue.get_task(d.task_id)
        now = self.clock.now()
        wk = self.config.weekly_window_key
        reserve = int(d.estimates_bp[wk]) if wk is not None else 0
        self._hook("before_claim")
        att = lifecycle.claim(
            self.store, scope_id=self.scope_id, task_id=task.task_id,
            expected_checkpoint_revision=task.checkpoint_revision, slice_name=d.slice_name,
            estimates_bp=d.estimates_bp, reserve_bp=reserve, admission_observation_id=obs.observation_id,
            policy_revision=self.config.revision, claim_day=local_day(self.config, now), now=now,
            pre_commit=lambda: self._hook("before_claim_commit"))
        self._hook("after_claim_commit")
        return self._run_attempt(att.attempt_id, obs, kickstart=d.kickstart)

    def _released(self, attempt_id: str, task_id: str, state: str, reasons: tuple[str, ...]) -> StepResult:
        return StepResult(StepKind.RELEASED, attempt_id=attempt_id, task_id=task_id, task_state=state, reasons=reasons)

    def _run_attempt(self, attempt_id: str, admission: QuotaObservation, *, kickstart: bool = False) -> StepResult:
        att = self.store.get_attempt(attempt_id)
        task = self.queue.get_task(att.task_id)
        wl = self.workloads.get((task.workload_kind, task.workload_version))
        rel = lambda reason, **kw: self._released(  # noqa: E731
            attempt_id, task.task_id, lifecycle.release_attempt(self.store, self.clock.now(), attempt_id,
                                                                 reason=reason, rng_value=self._rng(), **kw),
            (reason,))
        if wl is None:
            return rel("no workload registered", failure=WorkloadFailure(WorkloadFailureKind.INVALID_INPUT,
                                                                         "no workload registered"))
        spec = next(s for s in task.slices if s.name == att.slice_name)
        checkpoint = result_from_dict(task.checkpoint)
        try:
            ctx = wl.prepare_context(task.task_id, attempt_id, task.payload, att.slice_name, checkpoint)
        except Exception as exc:
            ctx = WorkloadFailure(WorkloadFailureKind.TRANSIENT, f"prepare_context raised {type(exc).__name__}", True)
        if isinstance(ctx, WorkloadFailure):
            return rel(f"prepare_context failed: {ctx.detail}", failure=ctx)
        try:
            handle = self.executor.prepare(attempt_id, ctx.workspace, task.thread_id)
        except Exception as exc:
            return rel(f"executor.prepare failed: {type(exc).__name__}", transient=True)
        lifecycle.save_handle(self.store, self.clock.now(), attempt_id, handle)
        self._hook("after_prepare")

        obs = admission
        if self.clock.monotonic() - obs.received_mono > self.config.snapshot_max_age_s:
            fresh = self._read_quota()
            if not isinstance(fresh, QuotaObservation):
                return rel(f"refresh read failed: {fresh.kind.value}")
            obs = fresh
        now = self.clock.now()
        state = self.queue.durable_state(self.scope_id, self.config, now)
        ledger = self.store.require_ledger(attempt_id)
        rv = revalidate_claim(self.config, state, spec, ledger.reserved_bp, obs, now, self.clock.monotonic(),
                              claim_day=date.fromisoformat(att.claim_day), claim_policy_revision=att.policy_revision,
                              kickstart=kickstart)
        if not rv.ok:
            return rel("revalidation failed: " + ",".join(r.value for r in rv.reasons))
        self._hook("before_dispatch_intent")

        now = self.clock.now()
        turn_deadline = now + timedelta(seconds=self.wcfg.turn_timeout_s)
        if task.deadline_dt is not None:
            turn_deadline = min(turn_deadline, task.deadline_dt)
        cap = turn_deadline_cap(self.config, obs)  # never cross the short reset (tail rule)
        if cap is not None:
            turn_deadline = min(turn_deadline, max(cap, now))  # past the cap already: interrupt at the first tick
        idle_key = period = None
        if kickstart:
            short = obs.windows.get(SHORT_KEY)
            idle_key = iso(short.resets_at) if short is not None and short.resets_at is not None else "idle"
            wk = self.config.weekly_window_key
            period = obs.windows[wk].epoch_id if wk is not None and wk in obs.windows else None
        refused = lifecycle.commit_dispatch_intent(
            self.store, now, attempt_id, baseline_observation_id=obs.observation_id, config=self.config,
            turn_deadline=turn_deadline, dispatch_deadline=now + timedelta(seconds=self.wcfg.dispatch_timeout_s),
            on_commit=(lambda c: self.store.mark_kickstart_fired(c, self.scope_id, now, attempt_id, idle_key, period))
            if kickstart else None)
        if refused:
            return self._released(attempt_id, task.task_id, self.queue.get_task(task.task_id).state, refused)
        self._hook("after_dispatch_intent")

        att = self.store.get_attempt(attempt_id)
        request = TurnRequest(attempt_id, att.correlation_id, ctx.prompt, ctx.settings,
                              self.clock.monotonic() + (turn_deadline - now).total_seconds())
        try:
            result = self.executor.dispatch(handle, request)
        except Exception as exc:  # the write may have happened: ambiguous, never replayed
            result = DispatchResult(DispatchOutcome.UNKNOWN, detail=f"dispatch raised {type(exc).__name__}")
        self._hook("after_executor_dispatch")

        if result.outcome is DispatchOutcome.ACCEPTED and result.turn_id:
            lifecycle.ack_running(self.store, self.clock.now(), attempt_id, result.turn_id)
        elif result.outcome in (DispatchOutcome.REJECTED, DispatchOutcome.UNSENT):
            if result.retry_at is not None:
                self.store.set_provider_retry(self.scope_id, "dispatch", result.retry_at, self.clock.now())
            if kickstart:  # definitely no turn: the kickstart did not happen, allow another at once
                self.store.release_kickstart(self.scope_id, attempt_id, self.clock.now())
            return rel(f"dispatch {result.outcome.value}: {result.detail}", transient=True)
        else:
            lifecycle.set_recovery_reason(self.store, self.clock.now(), attempt_id,
                                          RecoveryReason.DISPATCH_UNKNOWN, result.detail)
        return self._follow(self.store.get_attempt(attempt_id))

    # ----------------------------------------------- outstanding / recovery
    def _handle_outstanding(self, att: Mapping[str, Any]) -> StepResult:
        phase = att["phase"]
        if phase == PREPARED:  # cannot have sent a model turn
            state = lifecycle.release_attempt(self.store, self.clock.now(), att["attempt_id"],
                                              reason="recovery: prepared attempt was never sent")
            return self._released(att["attempt_id"], att["task_id"], state, ("prepared_never_sent",))
        if phase in (DISPATCHING, RUNNING):
            return self._follow(att)
        if att["settlement_state"] == "pending":
            return self._settle_and_resolve(att)
        return StepResult(StepKind.OUTSTANDING, attempt_id=att["attempt_id"], task_id=att["task_id"],
                          reasons=(att["recovery_reason"] or "unsettled",))

    def _outstanding(self, att: Mapping[str, Any], reason: str) -> StepResult:
        return StepResult(StepKind.OUTSTANDING, attempt_id=att["attempt_id"], task_id=att["task_id"], reasons=(reason,))

    def _inspect(self, handle: Any, turn_id: str | None) -> TurnState:
        try:
            return self.executor.inspect(handle, turn_id)
        except Exception as exc:
            return TurnState(TurnStatus.UNKNOWN, detail=f"inspect raised {type(exc).__name__}")

    def _follow(self, att: Mapping[str, Any]) -> StepResult:
        """Observe a dispatching/running attempt until terminal evidence, monitoring limits."""
        attempt_id = att["attempt_id"]
        handle = handle_from_dict(loads(att["handle_json"]))
        task = self.queue.get_task(att["task_id"])
        wl = self.workloads.get((task.workload_kind, task.workload_version))
        baseline = self.store.load_observation(att["baseline_observation_id"])
        claim_day = date.fromisoformat(att["claim_day"])
        charged, reserved = self.store.ledger_totals(self.scope_id, claim_day)
        own = self.store.require_ledger(attempt_id).reserved_bp
        other_reserved = reserved - own
        turn_id = att["turn_id"]
        acked = att["phase"] == RUNNING
        interrupted = bool(att["interrupt_requested"])
        interrupt_mono: float | None = None
        last_valid = self.clock.monotonic()
        last_read: float | None = None
        latest: QuotaObservation | QuotaReadFailure | None = None
        while True:
            st = self._inspect(handle, turn_id)
            if st.status in (TurnStatus.NOT_FOUND, TurnStatus.UNKNOWN):
                kind = RecoveryReason.TURN_NOT_FOUND if st.status is TurnStatus.NOT_FOUND else RecoveryReason.TURN_UNKNOWN
                lifecycle.set_recovery_reason(self.store, self.clock.now(), attempt_id, kind)
                return self._outstanding(att, kind.value)
            if st.turn_id and turn_id is None:
                turn_id = st.turn_id
            if st.status not in _TERMINAL_TURN and turn_id and not acked:
                lifecycle.ack_running(self.store, self.clock.now(), attempt_id, turn_id)
                acked = True
            if st.status in _TERMINAL_TURN:
                break

            now_m, now = self.clock.monotonic(), self.clock.now()
            cur = self.queue.get_task(task.task_id)
            stop = bool(cur.cancel_requested or self.store.get_scope(self.scope_id).stopped)
            if last_read is None or now_m - last_read >= self.config.active_monitor_interval_s:
                latest = self._read_quota()
                last_read = now_m
                if isinstance(latest, QuotaObservation) and baseline is not None and \
                        monitor_observation_valid(self.config, latest, baseline, now_m):
                    last_valid = latest.received_mono
            deadline_mono = now_m + (req_dt(att["turn_deadline"]) - now).total_seconds()
            md = monitor(
                self.config, baseline=cast(QuotaObservation, baseline), latest=latest, prior_day_charged_bp=charged,
                last_valid_mono=last_valid, now_mono=now_m, deadline_mono=deadline_mono, stop_requested=stop,
                interrupt_already_requested=interrupted, other_reserved_bp=other_reserved)
            if md.action is MonitorAction.REQUEST_INTERRUPT:
                if turn_id is None:
                    lifecycle.set_recovery_reason(self.store, now, attempt_id, RecoveryReason.INTERRUPT_NEEDS_TURN_ID)
                    return self._outstanding(att, RecoveryReason.INTERRUPT_NEEDS_TURN_ID.value)
                try:
                    self.executor.interrupt(handle, turn_id)
                except Exception:
                    pass  # not recorded as requested; retried on the next tick
                else:
                    lifecycle.mark_interrupt(self.store, now, attempt_id, [r.value for r in md.reasons])
                    interrupted, interrupt_mono = True, now_m
            elif md.action is MonitorAction.AWAIT_OUTCOME:
                if interrupt_mono is None:
                    interrupt_mono = now_m
                elif now_m - interrupt_mono > self.wcfg.interrupt_grace_s:
                    lifecycle.set_recovery_reason(self.store, now, attempt_id, RecoveryReason.INTERRUPT_UNCONFIRMED)
                    return self._outstanding(att, RecoveryReason.INTERRUPT_UNCONFIRMED.value)
            self.sleep(max(0.001, min(self.wcfg.poll_interval_s, md.next_check_mono - now_m)))

        terminal_at = self.clock.now()
        saved = self._capture(task, attempt_id, wl, st, turn_id)
        lifecycle.save_outcome(self.store, terminal_at, attempt_id, saved)
        self._hook("after_result_save")
        return self._settle_and_resolve(self.store.get_attempt(attempt_id))

    def _capture(self, task: Mapping[str, Any], attempt_id: str, wl: Workload | None, st: TurnState,
                 turn_id: str | None) -> dict:
        saved: dict[str, Any] = {"turn_status": st.status.value, "turn_id": turn_id or st.turn_id,
                                 "detail": st.detail, "result": None, "failure": None}
        if st.status is not TurnStatus.COMPLETED:
            return saved
        previous = result_from_dict(task["checkpoint"])
        if previous is not None and previous.status is not ResultStatus.CHECKPOINTED:
            previous = None
        if wl is None:
            outcome: Any = WorkloadFailure(WorkloadFailureKind.INVALID_OUTPUT, "no workload registered", False)
        else:
            try:
                outcome = wl.validate_result(task["task_id"], attempt_id, task["payload"], previous, st.output)
            except Exception as exc:
                outcome = WorkloadFailure(WorkloadFailureKind.INVALID_OUTPUT,
                                          f"validator raised {type(exc).__name__}", False)
        if isinstance(outcome, WorkloadResult) and outcome.status is ResultStatus.CHECKPOINTED:
            if not outcome.progress_marker or (previous is not None and outcome.progress_marker == previous.progress_marker):
                outcome = WorkloadFailure(WorkloadFailureKind.NO_PROGRESS, "progress marker did not advance", True)
        if isinstance(outcome, WorkloadResult):
            saved["result"] = result_to_dict(outcome)
        else:
            saved["failure"] = workload_failure_to_dict(outcome)
        return saved

    # ---------------------------------------------------------- settlement
    def _settle(self, att: Mapping[str, Any]) -> Verdict:
        """Poll to the settlement deadline and charge the maximum positive same-epoch delta.

        Epoch/scope changes make the attempt unsettled at once. Later regressions below an earlier
        positive reading are kept in evidence but never reduce the charge.
        """
        baseline = self.store.load_observation(att["baseline_observation_id"])
        terminal_at = req_dt(att["terminal_at"])
        deadline = terminal_at + timedelta(seconds=self.settlement.deadline_s)
        early = self.settlement.early_settle_stable_reads
        best: Verdict | None = None
        last_delta: int | None = None
        stable = 0
        regressions: list[int] = []
        while True:
            reading = self._read_quota()
            v = evaluate(self.config, self.settlement, baseline, reading, terminal_at)
            if v.kind in ("unsettled", "unavailable"):
                return v
            delta = v.evidence.get("delta_bp") if v.kind in ("charge", "wait") else None
            if v.kind == "charge" and v.charged_bp > 0:
                if best is None or v.charged_bp > best.charged_bp:
                    best = v
                elif v.charged_bp < best.charged_bp:
                    regressions.append(v.charged_bp)
                stable = stable + 1 if v.charged_bp == last_delta else 1
                last_delta = v.charged_bp
                if early is not None and stable >= early:
                    return self._with_regressions(best, regressions)
            else:
                stable, last_delta = 0, None
                if v.kind == "charge" and best is None:  # explicit zero-is-settlement flag
                    return v
                if best is not None and delta is not None:
                    regressions.append(delta)
            now = self.clock.now()
            if now >= deadline:  # at least one read always happens, even after a long outage
                return self._with_regressions(best, regressions) if best else finalize_at_deadline(v)
            self.sleep(min(self.settlement.poll_interval_s, (deadline - now).total_seconds()))

    @staticmethod
    def _with_regressions(best: Verdict, regressions: list[int]) -> Verdict:
        ev = {**best.evidence, "max_delta_bp": best.charged_bp}
        if regressions:
            ev["regressed_readings_bp"] = list(regressions)
        return Verdict(best.kind, best.charged_bp, best.reason, ev)

    def _settle_and_resolve(self, att: Mapping[str, Any]) -> StepResult:
        attempt_id = att["attempt_id"]
        verdict = self._settle(att)
        if verdict.kind == "unsettled":
            lifecycle.mark_unsettled(self.store, self.clock.now(), attempt_id, verdict.reason, verdict.evidence)
            return self._outstanding(att, verdict.reason)
        task = self.queue.get_task(att["task_id"])
        wl = self.workloads.get((task.workload_kind, task.workload_version))
        status = "unavailable" if verdict.kind == "unavailable" else "settled"
        res = lifecycle.resolve_attempt(
            self.store, self.clock.now(), attempt_id,
            Charge(status, verdict.charged_bp, {**verdict.evidence, "reason": verdict.reason}),
            rng_value=self._rng(), repeat_safe=bool(getattr(wl, "repeat_safe", False)),
            pre_commit=lambda: self._hook("before_resolve_commit"))
        self.store.finish_kickstart(self.scope_id, attempt_id, self.clock.now())  # no-op for other attempts
        if self.on_resolved is not None:
            try:
                self.on_resolved(attempt_id)
            except Exception:  # bookkeeping must never disturb the attempt lifecycle
                pass
        return StepResult(StepKind.RESOLVED, attempt_id=attempt_id, task_id=att["task_id"],
                          task_state=res["task_state"], reasons=(res["reason"],), charged_bp=res["charged_bp"])
