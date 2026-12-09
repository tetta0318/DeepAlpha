"""Shared harness for Phase 2 tests."""

from __future__ import annotations

import random
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from allowance_scheduler.interfaces import FakeClock
from allowance_scheduler.core.policy import PolicyConfig, SliceSpec, all_days_profile
from allowance_scheduler.core.settlement import SettlementConfig
from allowance_scheduler.core.store import Store
from allowance_scheduler.core.taskqueue import RetryPolicy, TaskQueue, TaskRequest
from allowance_scheduler.sim.fakes import FakeExecutor, FakeQuotaReader, FakeWorkload
from allowance_scheduler.core.worker import Worker

UTC = timezone.utc
TOKYO = ZoneInfo("Asia/Tokyo")
THU_NOON = datetime(2026, 12, 10, 12, 0, tzinfo=TOKYO).astimezone(UTC)

SLICE = SliceSpec("main", {"short": 100, "weekly": 200})


def profile(cap: int | None = None) -> PolicyConfig:
    cfg = all_days_profile("Asia/Tokyo", {"short": 1000, "weekly": 2000}, weekly_window_key="weekly")
    if cap is not None:
        from dataclasses import replace
        cfg = replace(cfg, daily_cap_bp=cap)
    return cfg


def req(key="k1", **kw) -> TaskRequest:
    base = dict(project_id="p", idempotency_key=key, workload_kind="fake", workload_version=1,
                payload={"x": 1}, slices=[SLICE], retry=RetryPolicy(backoff_base_s=10, backoff_cap_s=10))
    base.update(kw)
    return TaskRequest(**base)


class Env:
    def __init__(self, tmp_path, *, start=THU_NOON, cap=None, usage=1, script=None, settlement=None, **ex):
        self.path = tmp_path / "sched.db"
        self.clock = FakeClock(start)
        self.quota = FakeQuotaReader(self.clock)
        self.executor = FakeExecutor(self.clock, self.quota, usage_percent=usage, **ex)
        self.workload = FakeWorkload(script=script)
        self.cfg = profile(cap)
        self.settlement = settlement or SettlementConfig()
        self.stores: list[Store] = []
        self.store = self.new_store()
        self.queue = TaskQueue(self.store, self.clock)
        self.workers: list[Worker] = []

    def new_store(self) -> Store:
        s = Store(self.path)
        self.stores.append(s)
        return s

    def worker(self, *, crash_hook=None, store=None, **kw) -> Worker:
        w = Worker(store or self.store, "default", self.cfg, self.quota, self.executor,
                   {("fake", 1): self.workload}, self.clock, settlement=self.settlement,
                   rng=random.Random(1), crash_hook=crash_hook, **kw)
        self.workers.append(w)
        return w

    def crash_and_restart(self, worker: Worker, **kw) -> Worker:
        """Discard a crashed worker and open a fresh store+worker on the same database."""
        worker.close()
        self.new_store()
        s = self.stores[-1]
        self.queue = TaskQueue(s, self.clock)
        self.store = s
        return self.worker(store=s, **kw)

    def ledger(self):
        return self.store.all("SELECT * FROM ledger ORDER BY attempt_id")

    def task(self, task_id):
        return self.queue.get_task(task_id)
