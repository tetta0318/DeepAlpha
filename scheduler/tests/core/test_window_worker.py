"""P1.6-P1.8 through the worker: tail dispatching, deadline cap, kickstart (task, built-in, restart safety)."""

import random
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal

import pytest
from support.core_env import THU_NOON, Env, req

from allowance_scheduler.core.policy import KICKSTART_KIND, KICKSTART_PROJECT, SliceSpec
from allowance_scheduler.core.store import Store
from allowance_scheduler.core.taskqueue import TaskQueue
from allowance_scheduler.sim.fakes import CrashAt, FakeWorkload, SimulatedCrash
from allowance_scheduler.core.worker import StepKind, Worker


def make(tmp_path, **over):
    """An Env whose worker has the time-window policy and a fake `window-kickstart` workload registered."""
    ex = {k: over.pop(k) for k in ("usage", "turn_duration_s") if k in over}
    e = Env(tmp_path, **ex)
    e.cfg = replace(e.cfg, **over)
    e.kick_workload = FakeWorkload(KICKSTART_KIND)
    return e


def worker(e, **kw):
    w = Worker(e.store, "default", e.cfg, e.quota, e.executor,
               {("fake", 1): e.workload, (KICKSTART_KIND, 1): e.kick_workload}, e.clock, settlement=e.settlement,
               rng=random.Random(1), **kw)
    e.workers.append(w)
    return w


def small(name="small", short=100, weekly=100):
    return SliceSpec(name, {"short": short, "weekly": weekly})


def expire_short(e, minutes=10):
    e.quota.resets["short"] = e.clock.now() - timedelta(minutes=minutes)


def open_short_window_after_turns(e, hours=5):
    """Provider model: once a turn has run, the idle short window becomes ACTIVE with a fresh reset."""
    def hook():
        if e.executor.dispatch_count and e.quota.resets["short"] < e.clock.now():
            e.quota.base["short"] = Decimal(0)
            e.quota.events = [ev for ev in e.quota.events if ev[1] != "short"]
            e.quota.resets["short"] = e.clock.now() + timedelta(hours=hours)
            e.quota.epoch_tag["short"] = "s2"
    e.quota.pre_read.append(hook)


def internal_tasks(e):
    return e.store.all("SELECT * FROM task WHERE project_id=? ORDER BY created_at, task_id", (KICKSTART_PROJECT,))


# -------------------------------------------------------------- run period


def test_outside_run_period_nothing_dispatches_and_next_check_is_period_start(tmp_path):
    e = make(tmp_path, run_before_weekly_reset_hours=72)
    e.quota.resets["weekly"] = e.clock.now() + timedelta(hours=100)
    e.queue.enqueue(req())
    w = worker(e)
    r = w.run_once()
    assert r.kind is StepKind.WAIT and r.reasons == ("outside_run_period",)
    assert r.next_check_at == e.clock.now() + timedelta(hours=28)
    assert e.executor.dispatch_count == 0
    e.clock.advance(28 * 3600)  # exactly at the period start
    e.quota.resets["weekly"] = e.clock.now() + timedelta(hours=72)
    e.quota.resets["short"] = e.clock.now() + timedelta(hours=3)
    assert w.run_once().kind is StepKind.WAIT
    assert e.executor.dispatch_count == 1


# --------------------------------------------------------------------- tail


def test_tail_dispatches_several_tasks_in_one_tail_then_waits(tmp_path):
    e = make(tmp_path, short_tail_minutes=60)
    e.quota.resets["short"] = e.clock.now() + timedelta(minutes=50)
    ids = [e.queue.enqueue(req(f"k{i}")).task_id for i in range(3)]
    r = worker(e).run_once()
    assert e.executor.dispatch_count == 3
    assert [e.task(i).state for i in ids] == ["succeeded"] * 3
    assert r.kind is StepKind.WAIT and r.reasons == ("empty_queue",)


def test_before_tail_waits_until_tail_start_then_dispatches(tmp_path):
    e = make(tmp_path, short_tail_minutes=60)
    reset = e.clock.now() + timedelta(hours=3)
    e.quota.resets["short"] = reset
    e.queue.enqueue(req())
    w = worker(e)
    r = w.run_once()
    assert r.kind is StepKind.WAIT and r.reasons == ("before_short_tail",)
    assert r.next_check_at == reset - timedelta(minutes=60) and e.executor.dispatch_count == 0
    e.clock.advance((r.next_check_at - e.clock.now()).total_seconds() - 1)
    assert w.run_once().reasons == ("before_short_tail",)
    e.clock.advance(1)
    w.run_once()
    assert e.executor.dispatch_count == 1


def test_turn_is_interrupted_once_before_the_short_reset(tmp_path):
    e = make(tmp_path, short_tail_minutes=60, turn_duration_s=7200)
    reset = e.clock.now() + timedelta(minutes=30)
    e.quota.resets["short"] = reset
    t = e.queue.enqueue(req())
    interrupted_at = []
    real_interrupt = e.executor.interrupt
    e.executor.interrupt = lambda h, tid: (interrupted_at.append(e.clock.now()), real_interrupt(h, tid))[1]
    worker(e).step()
    att = e.queue.attempts(t.task_id)[0]
    assert att.turn_deadline == (reset - timedelta(seconds=60)).isoformat()
    assert e.executor.interrupt_count == 1 and att.interrupt_requested == 1
    assert len(interrupted_at) == 1 and reset - timedelta(seconds=60) <= interrupted_at[0] < reset  # before the reset


def test_dispatch_is_allowed_when_less_time_remains_than_the_margin_and_interrupts_once(tmp_path):
    e = make(tmp_path, short_tail_minutes=60, turn_duration_s=600)
    e.quota.resets["short"] = e.clock.now() + timedelta(seconds=30)
    t = e.queue.enqueue(req())
    worker(e).step()
    assert e.executor.dispatch_count == 1 and e.executor.interrupt_count == 1
    assert e.queue.attempts(t.task_id)[0].interrupt_requested == 1


def test_turn_deadline_is_not_capped_without_the_tail_rule(tmp_path):
    e = make(tmp_path, turn_duration_s=60)
    e.quota.resets["short"] = e.clock.now() + timedelta(seconds=30)
    t = e.queue.enqueue(req())
    worker(e).step()
    assert e.executor.interrupt_count == 0
    assert e.task(t.task_id).state == "succeeded"


# ---------------------------------------------------------------- kickstart


def test_kickstart_sends_exactly_the_smallest_task_up_to_300(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    big = e.queue.enqueue(req("big", slices=[small("s", 900, 100)]))
    mid = e.queue.enqueue(req("mid", slices=[small("s", 250, 100)]))
    tiny = e.queue.enqueue(req("tiny", slices=[small("s", 120, 100)]))
    r = worker(e).run_once()
    assert e.executor.dispatch_count == 1
    assert e.task(tiny.task_id).state == "succeeded"
    assert e.task(mid.task_id).state == "queued" and e.task(big.task_id).state == "queued"
    assert r.kind is StepKind.WAIT  # idle until an ACTIVE short window is seen
    assert not internal_tasks(e)
    assert e.store.kickstart_fired("default")
    first = e.store.one("SELECT reasons_json FROM decision WHERE action='dispatch'")
    assert "kickstart" in first.reasons_json


def test_kickstart_falls_back_to_the_builtin_turn_as_an_internal_task(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    user = e.queue.enqueue(req("user", slices=[small("s", 900, 100)]))
    worker(e).run_once()
    assert e.executor.dispatch_count == 1
    (kick,) = internal_tasks(e)
    assert kick.workload_kind == KICKSTART_KIND and kick.state == "succeeded" and kick.priority == 99
    assert kick.idempotency_key.startswith("kickstart:")
    assert e.task(user.task_id).state == "queued"
    assert [c.task_id for c in e.queue.candidates("default")] == [user.task_id]  # internal tasks are not pending work
    (led,) = [x for x in e.ledger() if x.status == "settled"]
    assert led.reserved_bp == 20


def test_kickstart_does_nothing_on_an_empty_queue(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    r = worker(e).run_once()
    assert r.kind is StepKind.WAIT and r.reasons == ("empty_queue",)
    assert e.executor.dispatch_count == 0 and not internal_tasks(e)
    assert not e.store.kickstart_fired("default")


def test_no_second_kickstart_across_restart_until_the_window_is_active_again(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    e.queue.enqueue(req("one", slices=[small("s", 900, 100)]))
    worker(e).run_once()
    assert e.executor.dispatch_count == 1 and e.store.kickstart_fired("default")
    for w in list(e.workers):
        w.close()
    e.new_store()  # a restarted process on the same database
    e.store = e.stores[-1]
    e.queue = TaskQueue(e.store, e.clock)
    e.queue.enqueue(req("two", slices=[small("s", 900, 100)]))
    w2 = worker(e)
    for _ in range(3):
        assert w2.run_once().kind is StepKind.WAIT
    assert e.executor.dispatch_count == 1  # still idle after the restart: no second kickstart
    e.quota.resets["short"] = e.clock.now() + timedelta(hours=4)  # the window runs again
    w2.run_once()
    assert not e.store.kickstart_fired("default")
    assert e.executor.dispatch_count == 3  # built-in kickstart, then the two waiting tasks by ordinary admission
    expire_short(e)
    e.queue.enqueue(req("three", slices=[small("s", 900, 100)]))
    w2.run_once()
    assert e.store.kickstart_fired("default") and e.executor.dispatch_count == 4  # a later idle stretch is kickstarted


def test_kickstart_is_refused_outside_the_run_period(tmp_path):
    e = make(tmp_path, kickstart=True, run_before_weekly_reset_hours=72)
    expire_short(e)
    e.quota.resets["weekly"] = e.clock.now() + timedelta(hours=100)
    e.queue.enqueue(req("t", slices=[small("s", 100, 100)]))
    r = worker(e).run_once()
    assert r.reasons == ("outside_run_period",) and e.executor.dispatch_count == 0
    assert not e.store.kickstart_fired("default") and not internal_tasks(e)


def test_kickstart_is_refused_when_weekly_headroom_is_insufficient(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    e.quota.base["weekly"] = Decimal("89.85")  # headroom 15 bp < the 20 bp built-in turn
    e.queue.enqueue(req("t", slices=[small("s", 100, 100)]))
    r = worker(e).run_once()
    assert r.kind is StepKind.WAIT and r.reasons == ("insufficient_window",)
    assert e.executor.dispatch_count == 0 and not e.store.kickstart_fired("default")


def test_crash_before_dispatch_intent_leaves_no_kickstart_mark_and_retries_cleanly(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    e.queue.enqueue(req("t", slices=[small("s", 900, 100)]))
    w = worker(e, crash_hook=CrashAt("before_dispatch_intent"))
    with pytest.raises(SimulatedCrash):
        w.step()
    w.close()
    e.new_store()
    e.store = e.stores[-1]
    e.queue = TaskQueue(e.store, e.clock)
    assert not e.store.kickstart_fired("default")
    worker(e).run_once()
    assert e.executor.dispatch_count == 1 and e.store.kickstart_fired("default")
    states = sorted(t.state for t in internal_tasks(e))
    assert states == ["cancelled", "succeeded"]  # the orphaned first task was cancelled, one kickstart ran


def test_crash_after_dispatch_intent_keeps_the_kickstart_mark(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    e.queue.enqueue(req("t", slices=[small("s", 900, 100)]))
    w = worker(e, crash_hook=CrashAt("after_dispatch_intent"))
    with pytest.raises(SimulatedCrash):
        w.step()
    w.close()
    store = Store(e.path)
    try:
        assert store.kickstart_fired("default")  # committed in the dispatch-intent transaction
    finally:
        store.close()


def test_idle_window_then_tail_end_to_end_in_the_worker(tmp_path):
    e = make(tmp_path, kickstart=True, short_tail_minutes=60, run_before_weekly_reset_hours=72)
    e.quota.resets["weekly"] = e.clock.now() + timedelta(hours=72)
    expire_short(e)
    open_short_window_after_turns(e, hours=5)
    a = e.queue.enqueue(req("a", slices=[small("s", 120, 100)]))
    b = e.queue.enqueue(req("b", slices=[small("s", 120, 100)]))
    w = worker(e)
    r = w.run_once()  # kickstart with a (smallest), then the window is ACTIVE with 5h left: before the tail
    assert sorted([e.task(a.task_id).state, e.task(b.task_id).state]) == ["queued", "succeeded"]  # exactly one
    assert r.reasons == ("before_short_tail",) and e.executor.dispatch_count == 1
    reset = e.quota.resets["short"]
    e.clock.advance((reset - timedelta(minutes=60) - e.clock.now()).total_seconds())
    w.run_once()  # the tail has started: b goes out
    assert e.task(a.task_id).state == e.task(b.task_id).state == "succeeded" and e.executor.dispatch_count == 2
