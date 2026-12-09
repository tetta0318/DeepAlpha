"""Independent verification of P1.6-P1.8 derived from docs/01-quota-policy.md (time-window section)."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

from allowance_scheduler.interfaces import QuotaObservation, WindowReading, percent_to_bp_ceil
from allowance_scheduler.core.policy import (
    Action, DurableState, Reason, SliceSpec, TaskCandidate, decide, deepalpha_profile, turn_deadline_cap,
)

T = datetime(2026, 12, 11, 3, 0, tzinfo=timezone.utc)  # Fri 12:00 JST
CFG = deepalpha_profile()


def obs(short_reset, weekly_reset, short_pct="40", weekly_pct="50"):
    def w(key, pct, reset, dur):
        return WindowReading(key, Decimal(pct), percent_to_bp_ceil(Decimal(pct)), reset, dur,
                             f"codex|{dur}|{int(reset.timestamp())}")
    return QuotaObservation("o", CFG.scope_id, CFG.mapping_revision, T, T, 10.0, 10.0,
                            {"short": w("short", short_pct, short_reset, 300),
                             "weekly": w("weekly", weekly_pct, weekly_reset, 10080)})


def task(tid, short, weekly=10):
    return TaskCandidate(tid, 0, T - timedelta(minutes=1), [SliceSpec("s", {"short": short, "weekly": weekly})])


def run(o, tasks, state=DurableState()):
    return decide(CFG, state, tasks, o, T, 10.0)


def test_run_period_boundary():
    ok = run(obs(T + timedelta(minutes=60), T + timedelta(hours=72)), [task("a", 500)])
    assert ok.action is Action.DISPATCH
    early = run(obs(T + timedelta(minutes=60), T + timedelta(hours=72, seconds=1)), [task("a", 500)])
    assert early.action is not Action.DISPATCH and Reason.OUTSIDE_RUN_PERIOD in early.reasons
    assert early.next_check_at == T + timedelta(seconds=1)


def test_short_tail_boundary():
    wk = T + timedelta(hours=24)
    assert run(obs(T + timedelta(minutes=60), wk), [task("a", 500)]).action is Action.DISPATCH
    before = run(obs(T + timedelta(minutes=60, seconds=1), wk), [task("a", 500)])
    assert Reason.BEFORE_SHORT_TAIL in before.reasons and before.next_check_at == T + timedelta(seconds=1)


def test_tail_still_keeps_short_reserve():
    wk = T + timedelta(hours=24)
    # short used 89% -> headroom 10000-8900-1000 = 100
    assert run(obs(T + timedelta(minutes=30), wk, short_pct="89"), [task("a", 100)]).action is Action.DISPATCH
    assert run(obs(T + timedelta(minutes=30), wk, short_pct="89"), [task("a", 101)]).action is not Action.DISPATCH


def test_deadline_cap_is_reset_minus_margin():
    o = obs(T + timedelta(minutes=30), T + timedelta(hours=24))
    assert turn_deadline_cap(CFG, o) == T + timedelta(minutes=30) - timedelta(seconds=60)


def test_kickstart_picks_smallest_small_task_when_idle():
    o = obs(T - timedelta(minutes=5), T + timedelta(hours=24))  # short reset already passed -> idle
    d = run(o, [task("big", 900), task("small", 200), task("mid", 300)])
    assert d.action is Action.DISPATCH and d.task_id == "small" and Reason.KICKSTART in d.reasons


def test_no_kickstart_outside_run_period_or_after_one_fired():
    idle_out = obs(T - timedelta(minutes=5), T + timedelta(hours=100))
    assert run(idle_out, [task("small", 200)]).action is not Action.DISPATCH
    idle_in = obs(T - timedelta(minutes=5), T + timedelta(hours=24))
    assert run(idle_in, [task("small", 200)], DurableState(kickstart_fired=True)).action is not Action.DISPATCH
