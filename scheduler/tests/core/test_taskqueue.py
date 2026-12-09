"""P2.1 queue semantics and store invariants."""

import sqlite3
from datetime import timedelta

import pytest
from support.core_env import SLICE, THU_NOON, Env, req

from allowance_scheduler.core.lock import ExclusiveLock, LockHeldError
from allowance_scheduler.core.store import (
    IdempotencyConflict, InvalidTask, StateConflict, Store, SCHEMA_VERSION,
)
from allowance_scheduler.core.taskqueue import RetryPolicy
from allowance_scheduler.sim.fakes import FakeWorkload
from allowance_scheduler.core.worker import StepKind


def test_duplicate_enqueue_and_conflict(tmp_path):
    e = Env(tmp_path)
    a = e.queue.enqueue(req())
    assert e.queue.enqueue(req()).task_id == a.task_id
    with pytest.raises(IdempotencyConflict):
        e.queue.enqueue(req(payload={"x": 2}))
    assert e.queue.enqueue(req(project_id="other")).task_id != a.task_id


def test_dependency_validation(tmp_path):
    e = Env(tmp_path)
    with pytest.raises(InvalidTask):
        e.queue.enqueue(req(dependencies=["missing"]))
    with pytest.raises(InvalidTask):
        e.queue.enqueue(req(task_id="t1", dependencies=["t1"]))
    assert e.store.one("SELECT COUNT(*) AS n FROM task").n == 0
    with pytest.raises(InvalidTask):
        e.queue.enqueue(req(), workloads={})  # unknown workload


def test_dependency_ordering_and_failure_blocks_dependents(tmp_path):
    e = Env(tmp_path, script=["invalid"])
    pre = e.queue.enqueue(req("pre", retry=RetryPolicy(failure_retry_limit=0)))
    dep = e.queue.enqueue(req("dep", dependencies=[pre.task_id], priority=90))
    w = e.worker()
    r = w.run_once()  # prerequisite runs first even though dependent has higher priority
    assert e.task(pre.task_id).state == "failed"
    assert e.task(dep.task_id).state in ("queued", "blocked")
    w.step()
    d = e.task(dep.task_id)
    assert d.state == "blocked"
    assert d.block == {"prerequisite_id": pre.task_id, "outcome": "failed"}
    assert "prerequisite" in e.queue.transitions(dep.task_id)[-1].reason


def test_success_unblocks_dependent(tmp_path):
    e = Env(tmp_path)
    pre = e.queue.enqueue(req("pre"))
    dep = e.queue.enqueue(req("dep", dependencies=[pre.task_id]))
    w = e.worker()
    w.run_once()
    assert e.task(pre.task_id).state == "succeeded"
    assert e.task(dep.task_id).state == "succeeded"


def test_expired_work_never_starts(tmp_path):
    e = Env(tmp_path)
    t = e.queue.enqueue(req(deadline=THU_NOON + timedelta(seconds=10)))
    e.clock.advance(11)
    w = e.worker()
    w.step()
    assert e.task(t.task_id).state == "expired"
    assert e.executor.dispatch_count == 0
    assert e.queue.attempts(t.task_id) == []


def test_bounded_retries_terminalize(tmp_path):
    e = Env(tmp_path, script=["invalid"])
    t = e.queue.enqueue(req())
    w = e.worker()
    for _ in range(10):
        w.run_once()
        e.clock.advance(60)
        if e.task(t.task_id).state == "failed":
            break
    task = e.task(t.task_id)
    assert task.state == "failed" and task.terminal_reason == "retries_exhausted:invalid_output"
    assert e.executor.dispatch_count == 3  # first run + 2 retries
    assert all(x.status == "settled" for x in e.ledger())


def test_checkpoint_continuation_then_success_and_started_turn_limit(tmp_path):
    e = Env(tmp_path, script=["checkpoint", "checkpoint", "complete"])
    t = e.queue.enqueue(req())
    w = e.worker()
    w.run_once()
    task = e.task(t.task_id)
    assert task.state == "succeeded" and task.checkpoint_revision == 3
    assert task.failure_counts == {} and task.started_turns == 3
    assert [a.phase for a in e.queue.attempts(t.task_id)] == ["resolved"] * 3


def test_started_turn_limit(tmp_path):
    e = Env(tmp_path, script=["checkpoint"])
    t = e.queue.enqueue(req(retry=RetryPolicy(max_started_turns=2)))
    e.worker().run_once()
    task = e.task(t.task_id)
    assert task.state == "failed" and task.terminal_reason == "started_turn_limit_reached"
    assert task.checkpoint["progress_marker"] == "step-2"


def test_no_progress_is_failure_and_blocked_result(tmp_path):
    e = Env(tmp_path, script=["checkpoint", "no_progress"])
    t = e.queue.enqueue(req())
    w = e.worker()
    w.run_once()  # checkpoint, then a non-advancing marker
    assert e.task(t.task_id).failure_counts == {"no_progress": 1}
    assert e.task(t.task_id).checkpoint["progress_marker"] == "step-1"
    sub = tmp_path / "sub"
    sub.mkdir()
    e3 = Env(sub, script=["block"])
    t3 = e3.queue.enqueue(req())
    e3.worker().run_once()
    task = e3.task(t3.task_id)
    assert task.state == "blocked" and task.block["required_action"] == "approve the thing"
    e3.queue.unblock(t3.task_id, "op", "approved")
    assert e3.task(t3.task_id).state == "queued"


def test_aging_freezes_while_ineligible_and_resets_after_dispatch(tmp_path):
    e = Env(tmp_path)
    gate = e.queue.enqueue(req("gate", runnable_at=THU_NOON + timedelta(hours=2)))
    e.queue.sweep("default")
    assert e.task(gate.task_id).eligible_since is None
    e.clock.advance(3 * 3600)
    e.queue.sweep("default")
    t = e.task(gate.task_id)
    assert t.eligible_since is not None
    cand = e.queue.candidates("default")[0]
    assert cand.eligible_since == THU_NOON + timedelta(hours=2)
    e.worker().run_once()
    assert e.task(gate.task_id).eligible_wait_s == 0


def test_cancel_queued_and_idempotent_terminal(tmp_path):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    assert e.queue.cancel(t.task_id, "op", "no") == "cancelled"
    assert e.queue.cancel(t.task_id, "op", "again") == "cancelled"
    assert e.store.one("SELECT COUNT(*) AS n FROM operator_event").n == 2


# ------------------------------------------------------------------- store


def test_migrations_idempotent(tmp_path):
    s = Store(tmp_path / "a.db")
    assert s.schema_version() == SCHEMA_VERSION
    s.migrate()
    s2 = Store(tmp_path / "a.db")
    assert [r.version for r in s2.all("SELECT * FROM schema_version ORDER BY version")] == list(range(1, SCHEMA_VERSION + 1))
    assert s.conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert s.conn.execute("PRAGMA synchronous").fetchone()[0] == 2
    assert s.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_partial_unique_index_rejects_second_outstanding_attempt(tmp_path):
    e = Env(tmp_path)
    e.worker().close()
    for k in ("a", "b"):
        e.queue.enqueue(req(k))
    ids = [r.task_id for r in e.store.all("SELECT task_id FROM task")]
    now = THU_NOON.isoformat()

    def ins(att, task, phase):
        e.store.conn.execute(
            "INSERT INTO attempt (attempt_id, task_id, scope_id, ordinal, slice_name, slice_revision, project_revision,"
            " policy_revision, phase, claim_day, claimed_at, checkpoint_revision, updated_at)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)", (att, task, "default", 1, "main", "r", "r", "p", phase, "2026-12-10", now, 0, now))

    ins("a1", ids[0], "running")
    with pytest.raises(sqlite3.IntegrityError):
        ins("a2", ids[1], "prepared")
    e.store.conn.execute("UPDATE attempt SET phase='resolved' WHERE attempt_id='a1'")
    ins("a2", ids[1], "prepared")  # allowed once the first is closed


def test_cas_conflict(tmp_path):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    with pytest.raises(StateConflict):
        with e.store.tx():
            e.store.cas("task", "task_id", t.task_id, {"state": "active"}, {"state": "queued"})
    with pytest.raises(StateConflict):
        with e.store.tx() as c:
            e.store.transition_task(c, t.task_id, "succeeded", "x", THU_NOON, expected_from="active")


def test_lock_second_acquirer_fails(tmp_path):
    e = Env(tmp_path)
    w = e.worker()
    with pytest.raises(LockHeldError):
        e.worker(store=e.new_store())
    w.close()
    e.worker(store=e.new_store())  # released: now allowed
    assert ExclusiveLock(e.path).lock_path.endswith("sched.db.lock")
