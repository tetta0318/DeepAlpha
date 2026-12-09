"""Independent Phase 2 checks derived from docs/02-durable-queue.md."""

from datetime import timedelta

import pytest

from allowance_scheduler.core.lock import LockHeldError
from allowance_scheduler.sim.fakes import CrashAt, SimulatedCrash
from allowance_scheduler.core.worker import StepKind

from support.core_env import THU_NOON, Env, req


def test_partial_reflection_charges_full_delta_within_deadline(tmp_path):
    # The turn's usage is reported in two parts: 1% at the end, another 1% 20 s later.
    env = Env(tmp_path, usage=1)
    env.quota.add_usage(1, visible_at=THU_NOON + timedelta(seconds=50))
    env.queue.enqueue(req())
    r = env.worker().run_once()
    charges = [row["charged_bp"] for row in env.ledger()]
    assert charges == [200], (r, charges)


def test_crash_after_intent_never_replays(tmp_path):
    env = Env(tmp_path)
    tid = env.queue.enqueue(req()).task_id
    w = env.worker(crash_hook=CrashAt("after_dispatch_intent"))
    with pytest.raises(SimulatedCrash):
        w.run_once()
    w2 = env.crash_and_restart(w)
    r = w2.run_once()
    assert env.executor.dispatch_count == 0
    assert r.kind is StepKind.OUTSTANDING
    assert env.task(tid).state == "active"


def test_second_worker_cannot_start(tmp_path):
    env = Env(tmp_path)
    env.worker()
    with pytest.raises(LockHeldError):
        env.worker(store=env.new_store())


def test_ambiguous_zero_blocks_next_start(tmp_path):
    env = Env(tmp_path, usage=0)
    env.queue.enqueue(req("a"))
    env.queue.enqueue(req("b"))
    w = env.worker()
    r = w.run_once()
    assert r.kind is StepKind.OUTSTANDING
    assert env.executor.dispatch_count == 1
    env.clock.advance(600)
    w.run_once()
    assert env.executor.dispatch_count == 1  # unsettled attempt blocks further dispatch
