"""Independent verification of Phase 1, derived from docs/01-quota-policy.md."""

from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest

from allowance_scheduler.epoch import EpochId
from allowance_scheduler.interfaces import (
    QuotaFailureKind,
    QuotaObservation,
    QuotaReadFailure,
    WindowReading,
    percent_to_bp_ceil,
)
from support.legacy_profile import legacy_deepalpha_profile
from allowance_scheduler.core.policy import (
    Action,
    DurableState,
    MonitorAction,
    PolicyConfig,
    Reason,
    SliceSpec,
    TaskCandidate,
    all_days_profile,
    decide,
    deepalpha_profile,
    monitor,
    next_local_day_start,
)

UTC = timezone.utc
# Thursday 2026-12-10 12:00 JST == 03:00 UTC
THU_NOON_JST = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)
MONO = 5000.0


def obs(short_pct, weekly_pct, *, at=THU_NOON_JST, mono=MONO, weekly_epoch="w1", resets=None):
    resets = resets or at + timedelta(hours=3)
    win = {
        "short": WindowReading("short", Decimal(short_pct), percent_to_bp_ceil(Decimal(short_pct)), resets, 300, EpochId("s1", 300, 0)),
        "weekly": WindowReading("weekly", Decimal(weekly_pct), percent_to_bp_ceil(Decimal(weekly_pct)),
                                at + timedelta(days=3), 10080,
                                None if weekly_epoch is None else EpochId(weekly_epoch, 10080, 0)),
    }
    return QuotaObservation("o1", "default", "1", at, at, mono, mono, win)


def task(tid, prio, *slices, waited_since=THU_NOON_JST - timedelta(minutes=1), **kw):
    specs = [SliceSpec(n, {"short": s, "weekly": w}) for n, s, w in slices]
    return TaskCandidate(tid, prio, waited_since, specs, **kw)


CFG = legacy_deepalpha_profile()


def test_doc_worked_example():
    o = obs("88", "65")
    st = DurableState(charged_bp=700)
    a = task("a", 50, ("big", 250, 400))
    b = task("b", 10, ("small", 200, 400))
    d = decide(CFG, st, [a, b], o, THU_NOON_JST, MONO)
    assert (d.action, d.task_id, d.slice_name) == (Action.DISPATCH, "b", "small")


@pytest.mark.parametrize("used_weekly,expect", [("68", Action.DISPATCH), ("68.01", Action.WAIT)])
def test_weekly_reserve_equal_fits_one_bp_over_waits(used_weekly, expect):
    # 10000 - 6800 - 2000 = 1200 headroom == estimate
    d = decide(CFG, DurableState(), [task("t", 0, ("s", 100, 1200))], obs("0", used_weekly), THU_NOON_JST, MONO)
    assert d.action == expect
    if expect is Action.WAIT:
        assert d.blocking_windows == ("weekly",) and Reason.INSUFFICIENT_WINDOW in d.reasons


@pytest.mark.parametrize("charged,expect", [(1600, Action.DISPATCH), (1601, Action.WAIT)])
def test_daily_cap_equal_fits_one_bp_over_waits(charged, expect):
    d = decide(CFG, DurableState(charged_bp=charged), [task("t", 0, ("s", 100, 400))], obs("0", "0"), THU_NOON_JST, MONO)
    assert d.action == expect
    if expect is Action.WAIT:
        assert d.reasons == (Reason.DAILY_CAP,) and d.blocking_windows == ()


def test_short_only_blocker_wakes_at_short_reset_or_recheck():
    o = obs("89.5", "0")  # short headroom 50
    d = decide(CFG, DurableState(), [task("t", 0, ("s", 100, 100))], o, THU_NOON_JST, MONO)
    assert d.blocking_windows == ("short",)
    assert THU_NOON_JST < d.next_check_at <= THU_NOON_JST + timedelta(seconds=300)


def test_wednesday_to_thursday_boundary_jst():
    wed_late = datetime(2026, 12, 9, 14, 59, 59, tzinfo=UTC)  # Wed 23:59:59 JST
    d = decide(CFG, DurableState(), [task("t", 0, ("s", 1, 1))], None, wed_late, MONO)
    assert d.action is Action.WAIT and Reason.DISALLOWED_DAY in d.reasons
    assert d.next_check_at == datetime(2026, 12, 9, 15, 0, tzinfo=UTC)
    thu = wed_late + timedelta(seconds=1)
    d2 = decide(CFG, DurableState(), [task("t", 0, ("s", 1, 1))], None, thu, MONO)
    assert d2.action is Action.READ_QUOTA


def test_sunday_wait_goes_to_next_thursday():
    sun_night = datetime(2026, 12, 13, 15, 0, tzinfo=UTC)  # Mon 00:00 JST -> disallowed
    assert next_local_day_start(CFG, sun_night, allowed_only=True) == datetime(2026, 12, 16, 15, 0, tzinfo=UTC)


def test_dst_next_day_new_york():
    cfg = all_days_profile("America/New_York", {"weekly": 0})
    # 2026-03-08 is the spring-forward day in New York (23 hours)
    t = datetime(2026, 3, 8, 12, 0, tzinfo=UTC)
    assert next_local_day_start(cfg, t, allowed_only=False) == datetime(2026, 3, 9, 4, 0, tzinfo=UTC)


def test_stale_by_monotonic_even_if_wall_clock_same():
    o = obs("0", "0", mono=MONO - 15.001)
    d = decide(CFG, DurableState(), [task("t", 0, ("s", 1, 1))], o, THU_NOON_JST, MONO)
    assert d.action is Action.READ_QUOTA and d.task_id is None


def test_expired_short_reset_requires_refresh():
    o = obs("95", "0", resets=THU_NOON_JST)
    d = decide(CFG, DurableState(), [task("t", 0, ("s", 1, 1))], o, THU_NOON_JST, MONO)
    assert d.action is Action.REFRESH_QUOTA and d.task_id is None


def test_read_failure_never_dispatches_and_respects_retry_at():
    retry = THU_NOON_JST + timedelta(minutes=10)
    f = QuotaReadFailure(QuotaFailureKind.RATE_LIMITED, "default", THU_NOON_JST, THU_NOON_JST, retry_at=retry)
    d = decide(CFG, DurableState(), [task("t", 0, ("s", 1, 1))], f, THU_NOON_JST, MONO)
    assert d.action is not Action.DISPATCH and d.next_check_at >= retry


def test_pause_and_outstanding_need_no_read():
    for st in (DurableState(paused=True), DurableState(outstanding_attempt_id="a1")):
        d = decide(CFG, st, [task("t", 0, ("s", 1, 1))], None, THU_NOON_JST, MONO)
        assert d.action is Action.REFUSE and d.next_check_at > THU_NOON_JST


def test_aging_by_full_hours():
    since = THU_NOON_JST - timedelta(hours=2, minutes=59)
    low = task("low", 10, ("s", 1, 1), waited_since=since, eligible_since=since)
    high = task("high", 13, ("s", 1, 1), waited_since=THU_NOON_JST)
    d = decide(CFG, DurableState(), [high, low], obs("0", "0"), THU_NOON_JST, MONO)
    assert d.task_id == "high"  # 10 + 2 full hours < 13
    d = decide(CFG, DurableState(), [high, low], obs("0", "0"), THU_NOON_JST + timedelta(minutes=1), MONO)
    assert d.task_id == "low"  # 10 + 3 == 13, older waiting timestamp wins the tie


def test_aging_tie_goes_to_older_waiting_timestamp():
    since = THU_NOON_JST - timedelta(hours=2)
    low = task("low", 10, ("s", 1, 1), waited_since=since, eligible_since=since)
    high = task("high", 12, ("s", 1, 1), waited_since=THU_NOON_JST)
    d = decide(CFG, DurableState(), [high, low], obs("0", "0"), THU_NOON_JST, MONO)
    assert d.task_id == "low"


def test_slice_order_and_no_shrink():
    t = task("t", 0, ("whole", 500, 500), ("part", 100, 100))
    d = decide(CFG, DurableState(), [t], obs("86", "0"), THU_NOON_JST, MONO)  # short headroom 400
    assert d.slice_name == "part" and d.estimates_bp == {"short": 100, "weekly": 100}


def test_monitor_interrupts_once_on_cap_crossing():
    base = obs("0", "10")
    latest = obs("0", "30", mono=MONO + 15)  # +2000 bp weekly, cap 2000
    kw = dict(baseline=base, latest=latest, prior_day_charged_bp=0, last_valid_mono=MONO + 15,
              now_mono=MONO + 15, deadline_mono=MONO + 3600, stop_requested=False)
    first = monitor(CFG, interrupt_already_requested=False, **kw)
    assert first.action is MonitorAction.REQUEST_INTERRUPT and first.attempt_outstanding
    second = monitor(CFG, interrupt_already_requested=True, **kw)
    assert second.action is not MonitorAction.REQUEST_INTERRUPT and second.attempt_outstanding


def test_monitor_lost_observation_interrupts():
    base = obs("0", "10")
    f = QuotaReadFailure(QuotaFailureKind.TRANSPORT, "default", THU_NOON_JST, THU_NOON_JST)
    d = monitor(CFG, baseline=base, latest=f, prior_day_charged_bp=0, last_valid_mono=MONO,
                now_mono=MONO + 120, deadline_mono=MONO + 3600, stop_requested=False,
                interrupt_already_requested=False)
    assert d.action is MonitorAction.REQUEST_INTERRUPT
