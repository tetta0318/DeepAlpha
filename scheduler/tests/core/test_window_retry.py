"""Kickstart retry, pending and exhaustion rules (kickstart_retry_after_s, kickstart_max_attempts)."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from support.core_env import Env, req
from test_window_policy import KICK, NOW, MONO, expired, run, sl, task
from test_window_worker import expire_short, make, small, worker

from allowance_scheduler.epoch import EpochId
from allowance_scheduler.core.policy import Action, DurableState, Reason
from allowance_scheduler.core.store import Store
from allowance_scheduler.core.taskqueue import TaskQueue
from allowance_scheduler.core.worker import StepKind


def big(e, key):
    return e.queue.enqueue(req(key, slices=[small("s", 900, 100)]))  # over the limit: built-in kickstart


def row(e):
    return e.store.kickstart_row("default")


def reasons_of(r):
    return r.reasons


# ----------------------------------------------------------------- pure policy


def test_pending_then_retry_boundary_in_policy():
    finished = NOW - timedelta(seconds=899)
    st = DurableState(kickstart_fired=True, kickstart_attempts=1, kickstart_finished_at=finished,
                      kickstart_period="weekly|e1|x")
    o = expired()
    d = run(KICK, o, state=replace(st, kickstart_period=o.windows["weekly"].epoch_id))
    assert d.action is Action.WAIT and d.reasons == (Reason.KICKSTART_PENDING,)
    assert d.next_check_at == finished + timedelta(seconds=900)
    st2 = replace(st, kickstart_period=o.windows["weekly"].epoch_id, kickstart_finished_at=NOW - timedelta(seconds=900))
    assert run(KICK, o, state=st2).kickstart  # exactly 900 s after the attempt finished
    unfinished = replace(st2, kickstart_finished_at=None)
    assert run(KICK, o, state=unfinished).reasons == (Reason.KICKSTART_PENDING,)  # still running / unresolved


def test_exhausted_in_policy_and_new_period_resets():
    o = expired()
    epoch = o.windows["weekly"].epoch_id
    st = DurableState(kickstart_attempts=3, kickstart_period=epoch)
    d = run(KICK, o, state=st)
    assert d.action is Action.WAIT and d.reasons == (Reason.KICKSTART_EXHAUSTED,)
    assert run(KICK, o, state=replace(st, kickstart_attempts=2)).kickstart
    other = replace(st, kickstart_period=EpochId("weekly-other", 10080, 0))  # a different weekly epoch is a new run period
    assert run(KICK, o, state=other).kickstart
    assert run(replace(KICK, kickstart_max_attempts=4), o, state=st).kickstart


@pytest.mark.parametrize("change", [dict(kickstart_retry_after_s=-1), dict(kickstart_retry_after_s=float("nan")),
                                    dict(kickstart_max_attempts=0), dict(kickstart_max_attempts=1.5),
                                    dict(kickstart_max_attempts=True)])
def test_invalid_retry_settings(change):
    with pytest.raises(ValueError):
        replace(KICK, **change)
    assert replace(KICK, kickstart_retry_after_s=0, kickstart_max_attempts=1)


# ---------------------------------------------------------------------- worker


def test_rejected_kickstart_dispatch_rekickstarts_on_the_next_evaluation(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    big(e, "u")
    e.executor.dispatch_script.append("rejected")
    w = worker(e)
    r = w.step()  # the dispatch is rejected: definite non-dispatch
    assert r.kind is StepKind.RELEASED
    assert not e.store.kickstart_fired("default") and row(e).attempts == 1
    r = w.step()  # next evaluation kickstarts again, without waiting
    assert e.executor.dispatch_count == 2 and e.store.kickstart_fired("default") and row(e).attempts == 2


def test_completed_kickstart_with_idle_window_retries_only_after_900_s(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    big(e, "u")
    w = worker(e)
    r = w.run_once()
    assert e.executor.dispatch_count == 1 and r.reasons == ("kickstart_pending",)
    finished = e.store.kickstart_row("default").finished_at
    assert finished is not None and r.next_check_at == datetime.fromisoformat(finished) + timedelta(seconds=900)
    e.clock.advance(899 - (e.clock.now() - datetime.fromisoformat(finished)).total_seconds())
    assert w.run_once().reasons == ("kickstart_pending",) and e.executor.dispatch_count == 1
    e.clock.advance(1)
    w.run_once()
    assert e.executor.dispatch_count == 2 and row(e).attempts == 2


def test_three_unsuccessful_kickstarts_exhaust_until_active_or_new_period(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    big(e, "u")
    w = worker(e)
    for n in range(3):
        w.run_once()
        e.clock.advance(901)
    r = w.run_once()
    assert e.executor.dispatch_count == 3 and r.reasons == ("kickstart_exhausted",)
    e.clock.advance(10 * 3600)
    expire_short(e)
    assert w.run_once().reasons == ("kickstart_exhausted",) and e.executor.dispatch_count == 3
    e.quota.reset_weekly("w2")  # a new weekly epoch: a new run period
    w.run_once()
    assert e.executor.dispatch_count == 4 and row(e).attempts == 1


def test_active_short_window_resets_the_counter(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    big(e, "u")
    w = worker(e)
    for _ in range(2):
        w.run_once()
        e.clock.advance(901)
    assert row(e).attempts == 2
    e.quota.resets["short"] = e.clock.now() + timedelta(hours=3)  # the short window is ACTIVE again
    big(e, "v")
    w.run_once()
    assert row(e).attempts == 0 and not e.store.kickstart_fired("default")
    expire_short(e)
    big(e, "x")
    for _ in range(3):
        w.run_once()
        e.clock.advance(901)
    assert row(e).attempts == 3  # a full fresh allowance


def test_counters_survive_a_restart(tmp_path):
    e = make(tmp_path, kickstart=True)
    expire_short(e)
    big(e, "u")
    w = worker(e)
    for _ in range(3):
        w.run_once()
        e.clock.advance(901)
    w.close()
    e.new_store()
    e.store = e.stores[-1]
    e.queue = TaskQueue(e.store, e.clock)
    assert row(e).attempts == 3
    w2 = worker(e)
    assert w2.run_once().reasons == ("kickstart_exhausted",) and e.executor.dispatch_count == 3
    store = Store(e.path, readonly=True)
    try:
        assert store.kickstart_row("default").finished_at is not None
    finally:
        store.close()
