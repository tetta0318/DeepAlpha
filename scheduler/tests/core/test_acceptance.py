"""P4.1 (fake clock, fake provider through the Worker) and P4.2 (replayed queue ordering)."""

from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

from support.core_env import THU_NOON, TOKYO, UTC, Env, profile, req

from allowance_scheduler.interfaces import QuotaFailureKind, QuotaReadFailure
from allowance_scheduler.core.policy import SliceSpec, all_days_profile
from allowance_scheduler.core.worker import StepKind

SMALL = SliceSpec("small", {"short": 100, "weekly": 200})
HUGE = SliceSpec("huge", {"short": 100, "weekly": 900})


def dispatch_times(e: Env) -> list[tuple[str, datetime]]:
    rows = e.store.all("SELECT task_id, claimed_at FROM attempt ORDER BY claimed_at, ordinal")
    return [(r.task_id, datetime.fromisoformat(r.claimed_at)) for r in rows]


def drive(e: Env, w, *, until: datetime, hook=None, max_steps=6000):
    """Evaluate; when the worker waits, move the fake clock to its next check (the first eligible reevaluation)."""
    last = None
    for _ in range(max_steps):
        if hook is not None:
            hook()
        last = w.run_once()
        if e.clock.now() >= until:
            return last
        if last.kind in (StepKind.WAIT, StepKind.REFUSE) and last.next_check_at is not None:
            e.clock.set(min(last.next_check_at, until))
        elif last.kind is StepKind.OUTSTANDING:
            return last
    raise AssertionError("did not reach the target time")


def set_short(e: Env, used: int, tag: str, resets_in_s: float = 3 * 3600):
    e.quota.base["short"], e.quota.epoch_tag["short"] = Decimal(used), tag
    e.quota.events = [ev for ev in e.quota.events if ev[1] != "short"]
    e.quota.resets["short"] = e.clock.now() + timedelta(seconds=resets_in_s)


def roll_short(e: Env) -> None:
    """The provider opens a new short window whenever the current one ends."""
    if e.clock.now() >= e.quota.resets["short"]:
        set_short(e, 0, f"s-{int(e.clock.now().timestamp())}", 3 * 3600)


# ------------------------------------------------------------------ P4.1


def test_p41_short_window_exhaustion_and_replenishment_resume_at_first_reevaluation(tmp_path):
    e = Env(tmp_path)
    e.cfg = profile()
    e.quota.base["short"] = Decimal(95)  # 5% left, reserve 10%: nothing fits
    e.quota.resets["short"] = THU_NOON + timedelta(hours=1)
    t = e.queue.enqueue(req(slices=[SMALL]))
    w = e.worker()
    r = w.run_once()
    assert r.kind is StepKind.WAIT and "insufficient_window" in r.reasons
    assert r.decision.blocking_windows == ("short",)
    assert dispatch_times(e) == []
    reset_at = THU_NOON + timedelta(hours=1)
    flipped = False

    def hook():
        nonlocal flipped
        if not flipped and e.clock.now() >= reset_at:
            set_short(e, 0, "s2")  # the provider replenishes the short window at its reset
            flipped = True

    drive(e, w, until=reset_at + timedelta(minutes=10), hook=hook)
    assert flipped and e.task(t.task_id).state == "succeeded"
    (_, started), = dispatch_times(e)
    assert reset_at <= started <= reset_at + timedelta(seconds=profile().max_capacity_recheck_s)
    w.close()


def test_p41_weekly_exhaustion_and_replenishment(tmp_path):
    e = Env(tmp_path)
    e.cfg = profile()
    e.quota.base["weekly"] = Decimal(90)
    t = e.queue.enqueue(req(slices=[SMALL]))
    w = e.worker()
    r = w.run_once()
    assert "insufficient_window" in r.reasons and r.decision.blocking_windows == ("weekly",)
    reset_at = e.quota.resets["weekly"]
    done = False

    def hook():
        nonlocal done
        roll_short(e)
        if not done and e.clock.now() >= reset_at:
            e.quota.reset_weekly("w2", used=0)
            done = True

    drive(e, w, until=reset_at + timedelta(minutes=10), hook=hook)
    assert done and e.task(t.task_id).state == "succeeded"
    (_, started), = dispatch_times(e)
    assert reset_at <= started <= reset_at + timedelta(seconds=profile().max_capacity_recheck_s)
    # the post-reset reading is a new epoch; settlement used a same-epoch delta
    assert e.ledger()[0].status == "settled" and e.ledger()[0].charged_bp > 0
    w.close()


def test_p41_calendar_and_daily_cap(tmp_path):
    tokyo_wed_night = datetime(2026, 12, 9, 23, 0, tzinfo=TOKYO).astimezone(UTC)
    e = Env(tmp_path, start=tokyo_wed_night, usage=10)
    e.cfg = replace(all_days_profile("Asia/Tokyo", {"short": 1000, "weekly": 1000}, weekly_window_key="weekly"),
                    allowed_days=frozenset({3, 4, 5, 6}), daily_cap_bp=2000)  # Thu-Sun, cap 20% a day
    ids = [e.queue.enqueue(req(f"k{i}", slices=[SMALL])).task_id for i in range(3)]
    w = e.worker()
    r = w.run_once()
    assert r.kind is StepKind.WAIT and r.reasons == ("disallowed_day",)  # Wednesday
    thursday = datetime(2026, 12, 10, 0, 0, tzinfo=TOKYO).astimezone(UTC)
    assert r.next_check_at == thursday  # the next allowed civil midnight
    drive(e, w, until=thursday + timedelta(hours=1), hook=lambda: roll_short(e))
    done = [t for t in ids if e.task(t).state == "succeeded"]
    assert len(done) == 2  # 2 x 10% = the cap; the third is held by the daily cap, not by quota
    r = w.run_once()
    assert r.kind is StepKind.WAIT and "daily_cap" in r.reasons
    friday = datetime(2026, 12, 11, 0, 0, tzinfo=TOKYO).astimezone(UTC)
    assert r.next_check_at <= friday
    drive(e, w, until=friday + timedelta(hours=1), hook=lambda: roll_short(e))
    assert e.task(ids[2]).state == "succeeded"
    days = {x.claim_day for x in e.ledger()}
    assert days == {"2026-12-10", "2026-12-11"}
    w.close()


def test_p41_mid_turn_invalid_observation_interrupts_then_work_resumes(tmp_path):
    e = Env(tmp_path, turn_duration_s=120)
    e.cfg = profile()
    e.workload.script.extend(["complete"])
    t1 = e.queue.enqueue(req("a", slices=[SMALL], priority=50))
    t2 = e.queue.enqueue(req("b", slices=[SMALL], priority=10))
    bad = {"from": None, "until": None}
    orig = e.quota.read

    def read(scope, rev):
        now = e.clock.now()
        if bad["from"] and bad["from"] <= now < bad["until"]:
            return QuotaReadFailure(QuotaFailureKind.INVALID_VALUE, scope, now, now, "invalid")
        return orig(scope, rev)

    e.quota.read = read
    bad["from"], bad["until"] = THU_NOON + timedelta(seconds=20), THU_NOON + timedelta(seconds=75)
    w = e.worker()
    r = w.run_once()  # t1 is interrupted for loss of observation, settles after the readings return
    a1 = e.queue.attempts(t1.task_id)[0]
    assert a1.terminal_status == "interrupted"
    assert "observation_lost" in e.store.get_attempt(a1.attempt_id).diagnostics_json
    assert e.executor.interrupt_count == 1
    assert a1.phase == "resolved" and e.ledger()[0].status == "settled"
    # the other task dispatches straight after settlement (no idle interval), t1 waits for its retry time
    second = e.queue.attempts(t2.task_id)
    assert second and second[0].claimed_at == a1.updated_at
    retry_at = e.task(t1.task_id).retry_at_dt
    assert retry_at is not None
    drive(e, w, until=retry_at + timedelta(minutes=5))
    attempts = e.queue.attempts(t1.task_id)
    assert len(attempts) == 2
    started = datetime.fromisoformat(attempts[1].claimed_at)
    # first eligible reevaluation: the retry time had passed while the other task's turn ran, so the retry
    # starts the instant that turn settles
    assert started >= retry_at and started == datetime.fromisoformat(e.queue.attempts(t2.task_id)[0].updated_at)
    assert e.task(t1.task_id).state == "succeeded"
    w.close()


def test_p41_unsettled_attempt_blocks_admission_until_reconciled_and_survives_restart(tmp_path):
    e = Env(tmp_path, turn_duration_s=120)
    e.cfg = profile()
    t1 = e.queue.enqueue(req("a", slices=[SMALL], priority=50))
    e.queue.enqueue(req("b", slices=[SMALL], priority=10))
    orig = e.quota.read
    start = THU_NOON + timedelta(seconds=20)

    def read(scope, rev):
        now = e.clock.now()
        if now >= start:
            return QuotaReadFailure(QuotaFailureKind.INVALID_VALUE, scope, now, now, "invalid")
        return orig(scope, rev)

    e.quota.read = read
    w = e.worker()
    r = w.run_once()
    assert r.kind is StepKind.OUTSTANDING  # interrupted, settlement impossible: reservation retained
    assert e.executor.dispatch_count == 1
    w.close()
    # restart: a fresh store and worker see the same outstanding attempt and do not dispatch
    e.new_store()
    e.store = e.stores[-1]
    w2 = e.worker(store=e.store)
    for _ in range(3):
        r = w2.step()
        assert r.kind is StepKind.OUTSTANDING and e.executor.dispatch_count == 1
    assert [x.status for x in e.ledger()] == ["reserved"]
    e.quota.read = orig  # readings recover
    w2.reconcile(r.attempt_id, evidence={"terminal_status": "interrupted"}, reason="provider history checked",
                 actor="op", conservative_charge_bp=200)
    e.clock.advance(1)
    w2.run_once()
    assert e.executor.dispatch_count >= 2  # useful work resumed at the first eligible reevaluation
    assert t1.task_id in {a.task_id for a in e.store.all("SELECT task_id FROM attempt")}
    w2.close()


def test_p41_policy_and_ledger_survive_restart(tmp_path):
    e = Env(tmp_path, usage=10)
    e.cfg = replace(profile(), daily_cap_bp=2000)
    ids = [e.queue.enqueue(req(f"k{i}", slices=[SMALL])).task_id for i in range(3)]
    w = e.worker()
    w.run_once()
    assert sum(1 for t in ids if e.task(t).state == "succeeded") == 2
    w.close()
    e.new_store()
    e.store = e.stores[-1]
    w2 = e.worker(store=e.store)
    r = w2.run_once()
    assert r.kind is StepKind.WAIT and "daily_cap" in r.reasons  # the cap was reconstructed from the ledger
    assert e.store.get_scope("default").policy_revision == e.cfg.revision
    w2.close()


# ------------------------------------------------------------------ P4.2


def test_p42_oversized_priority_task_feasible_work_and_aged_task_after_reset(tmp_path):
    e = Env(tmp_path, usage=1)
    e.cfg = profile()
    e.cfg = replace(e.cfg, reserves_bp={"short": 1000, "weekly": 1000})
    e.quota.base["weekly"] = Decimal(85)  # headroom 500 bp after the 1000 bp reserve
    aged = e.queue.enqueue(req("aged", slices=[HUGE], priority=10)).task_id
    e.clock.set(THU_NOON + timedelta(hours=100))  # `aged` waits 100 hours while eligible
    high = e.queue.enqueue(req("high", slices=[HUGE], priority=90)).task_id
    s1 = e.queue.enqueue(req("s1", slices=[SMALL], priority=30)).task_id
    s2 = e.queue.enqueue(req("s2", slices=[SMALL], priority=20)).task_id
    w = e.worker()
    reset_at = e.quota.resets["weekly"]  # THU_NOON + 5 days = 120 h
    assert reset_at == THU_NOON + timedelta(hours=120)
    done = False

    def hook():
        nonlocal done
        roll_short(e)
        if not done and e.clock.now() >= reset_at:
            e.quota.reset_weekly("w2", used=0)
            done = True

    drive(e, w, until=reset_at + timedelta(hours=1), hook=hook)
    order = [t for t, _ in dispatch_times(e)]
    # the oversized high-priority task is skipped, feasible small work runs by priority, and the aged task
    # (effective priority 10 + 120 > 90 + 20) wins once capacity returns
    assert order == [s1, s2, aged, high]
    times = dict((t, at) for t, at in dispatch_times(e))
    assert times[aged] >= reset_at and times[aged] - reset_at <= timedelta(seconds=profile().max_capacity_recheck_s)
    # no idle interval after settlement while fresh evidence and a fitting slice exist
    s1_att, s2_att = e.queue.attempts(s1)[0], e.queue.attempts(s2)[0]
    assert s2_att.claimed_at == s1_att.updated_at
    # the skipped candidates and blocking reasons were recorded with the decisions
    decisions = e.store.all("SELECT detail_json FROM decision WHERE action='dispatch' ORDER BY id")
    assert '"insufficient_window"' in decisions[0].detail_json
    w.close()
