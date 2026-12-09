"""P2.2 crash recovery, P2.3 settlement scenarios, P2.4 races."""

from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from support.core_env import THU_NOON, TOKYO, UTC, Env, req

from allowance_scheduler.interfaces import QuotaFailureKind, QuotaReadFailure
from allowance_scheduler.core.settlement import SettlementConfig
from allowance_scheduler.sim.fakes import CrashAt, SimulatedCrash
from allowance_scheduler.core.worker import StepKind


def crash_run(e: Env, point: str):
    w = e.worker(crash_hook=CrashAt(point))
    with pytest.raises(SimulatedCrash):
        w.step()
    return e.crash_and_restart(w)


def settled(e):
    return [x for x in e.ledger() if x.status == "settled"]


# ---------------------------------------------------------------- P2.2


@pytest.mark.parametrize("point", ["before_claim_commit", "after_claim_commit", "after_prepare",
                                   "before_dispatch_intent"])
def test_crash_before_dispatch_intent_recovers_without_replay(tmp_path, point):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    w2 = crash_run(e, point)
    assert e.executor.dispatch_count == 0
    w2.run_once()
    assert e.executor.dispatch_count == 1
    assert e.task(t.task_id).state == "succeeded"
    assert len(settled(e)) == 1 and not [x for x in e.ledger() if x.status == "reserved"]
    if point != "before_claim_commit":
        assert [a.phase for a in e.queue.attempts(t.task_id)] == ["released", "resolved"]
        assert e.task(t.task_id).started_turns == 1  # the never-sent attempt consumed no turn slot


def test_crash_after_dispatch_intent_requires_reconcile_never_replays(tmp_path):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    w2 = crash_run(e, "after_dispatch_intent")
    for _ in range(3):
        r = w2.step()
        assert r.kind is StepKind.OUTSTANDING and r.reasons == ("turn_not_found_requires_reconcile",)
    assert e.executor.dispatch_count == 0
    assert e.task(t.task_id).state == "active"
    with pytest.raises(ValueError):  # evidence without terminal status is rejected
        w2.reconcile(r.attempt_id, evidence={}, reason="x", actor="op", proof_of_zero=True)
    w2.reconcile(r.attempt_id, evidence={"terminal_status": "not_dispatched", "reexecution_safe": True},
                 reason="provider history shows no turn", actor="op", proof_of_zero=True)
    assert e.task(t.task_id).state == "queued"
    led = e.ledger()[0]
    assert led.status == "reconciled" and led.charged_bp == 0
    assert e.store.one("SELECT * FROM operator_event WHERE operation='reconcile'").actor == "op"
    w2.run_once()
    assert e.task(t.task_id).state == "succeeded"
    assert e.executor.dispatch_count == 1


@pytest.mark.parametrize("point", ["after_executor_dispatch", "after_result_save", "before_resolve_commit"])
def test_crash_after_launch_settles_exactly_once(tmp_path, point):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    w = e.worker(crash_hook=CrashAt(point))
    with pytest.raises(SimulatedCrash):
        w.step()
    w2 = e.crash_and_restart(w)
    r = w2.run_once()
    assert e.executor.dispatch_count == 1
    assert e.task(t.task_id).state == "succeeded"
    assert len(settled(e)) == 1 and settled(e)[0].charged_bp == 100
    assert len(e.ledger()) == 1
    assert r.kind is StepKind.WAIT


def test_unknown_dispatch_is_adopted_when_turn_found(tmp_path):
    e = Env(tmp_path)
    e.executor.dispatch_script.append("unknown_started")
    t = e.queue.enqueue(req())
    e.worker().run_once()
    assert e.task(t.task_id).state == "succeeded" and e.executor.dispatch_count == 1


def test_unknown_dispatch_not_found_stays_outstanding(tmp_path):
    e = Env(tmp_path)
    e.executor.dispatch_script.append("unknown_not_started")
    e.queue.enqueue(req())
    w = e.worker()
    assert w.step().kind is StepKind.OUTSTANDING
    w2 = e.crash_and_restart(w)
    assert w2.step().kind is StepKind.OUTSTANDING
    assert e.executor.dispatch_count == 1


def test_rejected_dispatch_releases_and_counts_transient(tmp_path):
    e = Env(tmp_path)
    e.executor.dispatch_script.extend(["rejected", "unsent", "rejected"])
    t = e.queue.enqueue(req())
    w = e.worker()
    for _ in range(6):
        w.run_once()
        e.clock.advance(60)
    task = e.task(t.task_id)
    assert task.state == "failed" and task.terminal_reason.startswith("transient_retries_exhausted")
    assert task.started_turns == 0 and task.failure_counts == {}
    assert all(x.status == "released" for x in e.ledger())


# ---------------------------------------------------------------- P2.3


def test_same_epoch_delta_exact_decimal_ceiling(tmp_path):
    e = Env(tmp_path, usage=Decimal("0.255"))
    e.queue.enqueue(req())
    e.worker().run_once()
    assert settled(e)[0].charged_bp == 26


def test_delayed_reflection_within_deadline(tmp_path):
    e = Env(tmp_path, reflection_delay_s=20)
    t = e.queue.enqueue(req())
    e.worker().run_once()
    assert e.task(t.task_id).state == "succeeded" and settled(e)[0].charged_bp == 100


def test_ambiguous_zero_blocks_starts_across_restart(tmp_path):
    e = Env(tmp_path, reflection_delay_s=300)
    t1 = e.queue.enqueue(req("a"))
    t2 = e.queue.enqueue(req("b"))
    w = e.worker()
    r = w.run_once()
    assert r.kind is StepKind.OUTSTANDING and r.reasons == ("ambiguous_zero_delta",)
    led = e.ledger()[0]
    assert led.status == "reserved" and led.charged_bp is None and led.reserved_bp == 200
    first, other = (t1, t2) if e.task(t1.task_id).state == "active" else (t2, t1)
    assert e.task(first.task_id).state == "active"
    w2 = e.crash_and_restart(w)
    e.clock.advance(1000)  # even after usage becomes visible nothing auto-settles
    for _ in range(2):
        r = w2.run_once()
        assert r.kind is StepKind.OUTSTANDING and r.reasons == ("ambiguous_zero_delta",)
    assert e.executor.dispatch_count == 1
    assert e.task(other.task_id).state == "queued"
    st = e.queue.durable_state("default", e.cfg, e.clock.now())
    assert st.outstanding_attempt_id == r.attempt_id and st.reserved_bp == 200
    # operator documents the charge; a fresh admission read is still performed afterwards
    reads = e.quota.read_count
    w2.reconcile(r.attempt_id, evidence={"terminal_status": "completed"}, reason="provider UI shows 1%",
                 actor="op", charged_bp=100)
    assert e.task(first.task_id).state == "succeeded"
    e.crash_and_restart(w2).run_once()
    # the second task starts only after a fresh read (and is itself ambiguous: delay 300 s)
    assert e.quota.read_count > reads and e.executor.dispatch_count == 2
    assert e.task(other.task_id).state == "active"
    led = e.store.get_ledger(r.attempt_id)
    assert led.status == "reconciled" and led.charged_bp == 100 and led.reserved_bp == 200


def test_zero_delta_with_explicit_affirmative_flag(tmp_path):
    e = Env(tmp_path, usage=0, settlement=SettlementConfig(zero_delta_is_settlement=True))
    t = e.queue.enqueue(req())
    e.worker().run_once()
    assert e.task(t.task_id).state == "succeeded" and settled(e)[0].charged_bp == 0


def test_weekly_reset_between_readings_stays_unsettled(tmp_path):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    w = e.worker(crash_hook=CrashAt("after_result_save", action=lambda: e.quota.reset_weekly()))
    r = w.run_once()
    assert r.kind is StepKind.OUTSTANDING and r.reasons == ("epoch_changed",)
    assert e.ledger()[0].status == "reserved"
    assert e.crash_and_restart(w).step().reasons == ("epoch_changed",)
    assert e.task(t.task_id).state == "active"


def test_missing_reading_is_never_zero(tmp_path):
    e = Env(tmp_path)
    fail = QuotaReadFailure(QuotaFailureKind.TRANSPORT, "default", THU_NOON, THU_NOON)
    e.queue.enqueue(req())
    w = e.worker(crash_hook=CrashAt("after_result_save", action=lambda: e.quota.fail_next(fail, 500)))
    r = w.run_once()
    assert r.kind is StepKind.OUTSTANDING and r.reasons == ("unsettled:read_failed:transport",)
    assert e.ledger()[0].status == "reserved" and e.ledger()[0].charged_bp is None


def test_midnight_charges_claim_day(tmp_path):
    start = datetime(2026, 12, 10, 23, 59, 30, tzinfo=TOKYO).astimezone(UTC)
    e = Env(tmp_path, start=start, cap=2000, turn_duration_s=120)
    e.queue.enqueue(req())
    e.worker().run_once()
    led = settled(e)[0]
    assert led.claim_day == "2026-12-10" and led.charged_bp == 100
    from datetime import date
    assert e.store.ledger_totals("default", date(2026, 12, 10)) == (100, 0)
    assert e.store.ledger_totals("default", date(2026, 12, 11)) == (0, 0)
    assert e.clock.now().astimezone(TOKYO).date() == date(2026, 12, 11)


def test_no_weekly_window_charge_unavailable(tmp_path):
    from allowance_scheduler.core.policy import all_days_profile
    e = Env(tmp_path)
    e.cfg = all_days_profile("Asia/Tokyo", {"short": 1000})
    t = e.queue.enqueue(req(slices=[__import__("allowance_scheduler.core.policy", fromlist=["SliceSpec"]).SliceSpec(
        "main", {"short": 100})]))
    e.worker().run_once()
    led = e.ledger()[0]
    assert e.task(t.task_id).state == "succeeded" and led.status == "unavailable"


def test_reconcile_conservative_charge_blocks_daily_cap(tmp_path):
    e = Env(tmp_path, reflection_delay_s=300, cap=300)
    e.queue.enqueue(req("a"))
    e.queue.enqueue(req("b"))
    w = e.worker()
    r = w.run_once()
    with pytest.raises(ValueError):
        w.reconcile(r.attempt_id, evidence={"terminal_status": "completed"}, reason="r", actor="op",
                    conservative_charge_bp=50)  # below the reserved estimate
    w.reconcile(r.attempt_id, evidence={"terminal_status": "completed"}, reason="unknowable", actor="op",
                conservative_charge_bp=300)
    r2 = w.run_once()
    assert r2.kind is StepKind.WAIT and "daily_cap" in r2.reasons
    assert e.executor.dispatch_count == 1


# ---------------------------------------------------------------- P2.4


def test_pause_races_claim(tmp_path):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    w = e.worker(crash_hook=CrashAt("before_claim", action=lambda: e.queue.set_paused("default", True, "op", "r")))
    assert w.step().kind is StepKind.CONFLICT
    assert e.task(t.task_id).state == "queued" and e.queue.attempts(t.task_id) == [] and e.ledger() == []
    assert w.step().kind is StepKind.REFUSE
    e.queue.set_paused("default", False, "op", "go")
    w.run_once()
    assert e.task(t.task_id).state == "succeeded"


def test_pause_races_dispatch_intent(tmp_path):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    w = e.worker(crash_hook=CrashAt("before_dispatch_intent",
                                    action=lambda: e.queue.set_paused("default", True, "op", "r")))
    r = w.step()
    assert r.kind is StepKind.RELEASED and e.executor.dispatch_count == 0
    assert e.task(t.task_id).state == "queued"
    assert [x.status for x in e.ledger()] == ["released"] and e.queue.attempts(t.task_id)[0].phase == "released"
    assert e.task(t.task_id).started_turns == 0


def test_pause_after_intent_lets_attempt_finish(tmp_path):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    w = e.worker(crash_hook=CrashAt("after_dispatch_intent",
                                    action=lambda: e.queue.set_paused("default", True, "op", "r")))
    assert w.step().kind is StepKind.RESOLVED
    assert e.task(t.task_id).state == "succeeded" and e.executor.interrupt_count == 0
    assert w.step().kind is StepKind.REFUSE


def test_cancel_before_intent_prevents_launch(tmp_path):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    w = e.worker(crash_hook=CrashAt("before_dispatch_intent",
                                    action=lambda: e.queue.cancel(t.task_id, "op", "stop")))
    assert w.step().kind is StepKind.CONFLICT
    assert e.executor.dispatch_count == 0 and e.task(t.task_id).state == "cancelled"
    assert [x.status for x in e.ledger()] == ["released"]
    assert w.step().kind is StepKind.WAIT


def test_cancel_after_intent_interrupts_and_cancels_after_settlement(tmp_path):
    # an immediately interrupted turn shows no usage; the affirmative-zero flag lets it settle
    e = Env(tmp_path, settlement=SettlementConfig(zero_delta_is_settlement=True))
    t = e.queue.enqueue(req())
    w = e.worker(crash_hook=CrashAt("after_dispatch_intent",
                                    action=lambda: e.queue.cancel(t.task_id, "op", "stop")))
    r = w.step()
    assert r.kind is StepKind.RESOLVED and r.task_state == "cancelled"
    assert e.executor.interrupt_count == 1 and e.executor.dispatch_count == 1
    assert len(settled(e)) == 1


def test_completion_beats_cancel_race(tmp_path):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    w = e.worker(crash_hook=CrashAt("after_result_save", action=lambda: e.queue.cancel(t.task_id, "op", "late")))
    assert w.step().task_state == "succeeded"
