"""P1.6-P1.8 (pure policy): run period, short-window tail, deadline cap and kickstart decisions."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from allowance_scheduler.epoch import EpochId
from allowance_scheduler.interfaces import (
    QuotaObservation,
    WindowReading,
    WindowState,
    percent_to_bp_ceil,
)
from allowance_scheduler.core.policy import (
    Action,
    DurableState,
    Reason,
    SliceSpec,
    TaskCandidate,
    all_days_profile,
    decide,
    deepalpha_profile,
    kickstart_slice,
    monitor,
    revalidate_claim,
    turn_deadline_cap,
)

UTC = timezone.utc
NOW = datetime(2026, 12, 10, 3, 0, tzinfo=UTC)  # Thursday 12:00 JST
MONO = 5000.0
WEEK_RESET = NOW + timedelta(days=5)


def cfg(**over):
    base = all_days_profile("Asia/Tokyo", {"short": 1000, "weekly": 1000}, weekly_window_key="weekly")
    return replace(base, **over)


RUN_PERIOD = cfg(run_before_weekly_reset_hours=72)
TAIL = cfg(short_tail_minutes=60)
KICK = cfg(kickstart=True)
FULL = cfg(run_before_weekly_reset_hours=72, short_tail_minutes=60, kickstart=True)


def win(key, pct, resets, state=WindowState.ACTIVE, epoch="e1"):
    return WindowReading(key, Decimal(pct), percent_to_bp_ceil(Decimal(pct)), resets, 300 if key == "short" else 10080,
                         None if epoch is None else EpochId(f"{key}-{epoch}", 300 if key == "short" else 10080, 0), state)


def obs(*, short=10, weekly=10, short_reset=None, weekly_reset=WEEK_RESET, at=NOW, mono=MONO, short_state=WindowState.ACTIVE):
    short_reset = short_reset if short_reset is not None else at + timedelta(hours=3)
    wins = {"short": win("short", short, short_reset, short_state),
            "weekly": win("weekly", weekly, weekly_reset)}
    return QuotaObservation("o1", "default", "1", at, at, mono, mono, wins)


def sl(short=100, weekly=100, name="s"):
    return SliceSpec(name, {"short": short, "weekly": weekly})


def task(tid, *slices, prio=50, since=NOW - timedelta(minutes=5)):
    return TaskCandidate(tid, prio, since, slices or (sl(),))


def run(config, o, now=NOW, cands=None, state=None):
    return decide(config, state or DurableState(), cands if cands is not None else [task("a")], o, now, MONO)


# ------------------------------------------------------------------ P1.6 run period


def test_run_period_exact_start_is_allowed_one_second_earlier_waits_until_start():
    reset = NOW + timedelta(hours=72)
    d = run(RUN_PERIOD, obs(weekly_reset=reset))
    assert d.action is Action.DISPATCH and d.task_id == "a"
    early = NOW - timedelta(seconds=1)
    d = run(RUN_PERIOD, obs(weekly_reset=reset, at=early), now=early)
    assert d.action is Action.WAIT and d.reasons == (Reason.OUTSIDE_RUN_PERIOD,)
    assert d.next_check_at == NOW  # the period start
    late = NOW + timedelta(seconds=1)
    assert run(RUN_PERIOD, obs(weekly_reset=reset, at=late), now=late).action is Action.DISPATCH


def test_run_period_follows_a_moving_weekly_reset():
    o1 = obs(weekly_reset=NOW + timedelta(hours=80))
    d1 = run(RUN_PERIOD, o1)
    assert d1.reasons == (Reason.OUTSIDE_RUN_PERIOD,) and d1.next_check_at == NOW + timedelta(hours=8)
    o2 = obs(weekly_reset=NOW + timedelta(hours=72, seconds=-1))  # reset moved closer
    assert run(RUN_PERIOD, o2).action is Action.DISPATCH
    o3 = obs(weekly_reset=NOW + timedelta(hours=200))  # a new week: period closes again
    assert run(RUN_PERIOD, o3).next_check_at == NOW + timedelta(hours=128)


def test_run_period_is_independent_of_allowed_days():
    reset = NOW + timedelta(hours=10)
    sunday = datetime(2026, 12, 13, 3, 0, tzinfo=UTC)
    thu_only = replace(RUN_PERIOD, allowed_days={3})
    assert decide(thu_only, DurableState(), [task("a")], obs(weekly_reset=sunday + timedelta(hours=10), at=sunday),
                  sunday, MONO).reasons == (Reason.DISALLOWED_DAY,)  # in the period, wrong day
    assert run(thu_only, obs(weekly_reset=reset)).action is Action.DISPATCH
    far = obs(weekly_reset=NOW + timedelta(days=6))
    assert run(thu_only, far).reasons == (Reason.OUTSIDE_RUN_PERIOD,)  # right day, outside the period


def test_run_period_needs_a_valid_weekly_window():
    o = obs(weekly_reset=NOW - timedelta(seconds=1))
    d = run(RUN_PERIOD, o)
    assert d.action is Action.REFRESH_QUOTA and Reason.RESET_DUE in d.reasons
    missing = QuotaObservation("o1", "default", "1", NOW, NOW, MONO, MONO, {"short": obs().windows["short"]})
    d = run(RUN_PERIOD, missing)
    assert d.action is Action.WAIT and Reason.MISSING_WINDOW in d.reasons
    idle_weekly = obs()
    idle_weekly = replace(idle_weekly, windows={**idle_weekly.windows,
                                                "weekly": win("weekly", 0, None, WindowState.IDLE)})
    d = run(replace(RUN_PERIOD, idle_rule_verified=True), idle_weekly)
    assert d.action is Action.WAIT and d.reasons == (Reason.INVALID_OBSERVATION,)


def test_run_period_in_tokyo_around_local_midnight():
    # the period is a duration, not a calendar rule: it ignores the JST day boundary
    tokyo_midnight = datetime(2026, 12, 10, 15, 0, tzinfo=UTC)  # 00:00 JST Friday
    reset = tokyo_midnight + timedelta(hours=72)
    before = tokyo_midnight - timedelta(seconds=1)
    assert run(RUN_PERIOD, obs(weekly_reset=reset, at=before), now=before).reasons == (Reason.OUTSIDE_RUN_PERIOD,)
    assert run(RUN_PERIOD, obs(weekly_reset=reset, at=tokyo_midnight), now=tokyo_midnight).action is Action.DISPATCH


# --------------------------------------------------------------- P1.7 tail


def test_short_tail_exact_start_allowed_one_second_before_waits_for_tail():
    reset = NOW + timedelta(minutes=60)
    d = run(TAIL, obs(short_reset=reset))
    assert d.action is Action.DISPATCH
    early = NOW - timedelta(seconds=1)
    d = run(TAIL, obs(short_reset=reset, at=early), now=early)
    assert d.action is Action.WAIT and d.reasons == (Reason.BEFORE_SHORT_TAIL,) and d.next_check_at == NOW


def test_short_tail_inside_uses_normal_headroom_and_reserve():
    reset = NOW + timedelta(minutes=30)
    assert run(TAIL, obs(short_reset=reset, short=89)).action is Action.DISPATCH  # headroom exactly 100
    d = run(TAIL, obs(short_reset=reset, short=89.01))
    assert d.action is Action.WAIT and d.reasons == (Reason.INSUFFICIENT_WINDOW,) and d.blocking_windows == ("short",)


def test_short_tail_applies_only_to_an_active_short_window():
    verified = replace(TAIL, idle_rule_verified=True)
    idle = obs(short_state=WindowState.IDLE)
    idle = replace(idle, windows={**idle.windows, "short": win("short", 0, None, WindowState.IDLE)})
    assert run(verified, idle).action is Action.DISPATCH  # no tail restriction without an ACTIVE short window
    assert run(cfg(), obs(short_reset=NOW + timedelta(hours=3))).action is Action.DISPATCH  # unset: no restriction


def test_turn_deadline_cap_is_short_reset_minus_margin():
    o = obs(short_reset=NOW + timedelta(minutes=30))
    assert turn_deadline_cap(TAIL, o) == NOW + timedelta(minutes=30) - timedelta(seconds=60)
    assert turn_deadline_cap(replace(TAIL, short_reset_margin_s=0), o) == NOW + timedelta(minutes=30)
    assert turn_deadline_cap(replace(TAIL, short_reset_margin_s=90.5), o) == \
        NOW + timedelta(minutes=30) - timedelta(seconds=90.5)
    assert turn_deadline_cap(cfg(), o) is None  # tail rule not configured
    expired = obs(short_reset=NOW - timedelta(minutes=1))
    assert turn_deadline_cap(FULL, expired) is None  # idle: the window the turn starts is new
    # remaining time shorter than the margin: the cap lies in the past, dispatch is still allowed
    close = obs(short_reset=NOW + timedelta(seconds=30))
    assert turn_deadline_cap(TAIL, close) < NOW
    assert run(TAIL, close).action is Action.DISPATCH


def test_tail_dispatches_while_slices_fit_within_one_tail():
    reset = NOW + timedelta(minutes=50)
    st = DurableState()
    cands = [task("a", sl(300, 100)), task("b", sl(300, 100)), task("c", sl(300, 100))]
    used = 10
    picked = []
    for _ in range(4):
        d = decide(TAIL, st, cands, obs(short_reset=reset, short=used), NOW, MONO)
        if d.action is not Action.DISPATCH:
            break
        picked.append(d.task_id)
        cands = [c for c in cands if c.task_id != d.task_id]
        used += 30  # each turn consumes 30 percent of the short window
    assert picked == ["a", "b", "c"]
    assert d.action is Action.WAIT and d.reasons == (Reason.EMPTY_QUEUE,)


# ------------------------------------------------------------ P1.8 kickstart


def expired(minutes=10):
    return obs(short_reset=NOW - timedelta(minutes=minutes), short=97)


def test_kickstart_picks_smallest_short_estimate_within_limit():
    cands = [task("big", sl(600, 100, "big")), task("mid", sl(250, 100, "mid"), prio=90),
             task("tiny", sl(120, 100, "tiny"), prio=1)]
    d = run(KICK, expired(), cands=cands)
    assert d.action is Action.DISPATCH and d.reasons == (Reason.KICKSTART,) and d.kickstart
    assert (d.task_id, d.slice_name) == ("tiny", "tiny")


def test_kickstart_ties_follow_normal_ranking_and_boundary_is_inclusive():
    cands = [task("low", sl(300, 100), prio=1), task("high", sl(300, 100), prio=80)]
    d = run(KICK, expired(), cands=cands)
    assert d.task_id == "high" and d.slice_name == "s"  # exactly 300 is allowed; ties by ranking
    d = run(KICK, expired(), cands=[task("x", sl(301, 100))])
    assert d.kickstart and d.task_id is None  # 301 is over the limit: built-in turn


def test_kickstart_falls_back_to_builtin_turn_when_nothing_small_is_runnable():
    d = run(KICK, expired(), cands=[task("big", sl(900, 100))])
    spec = kickstart_slice(KICK)
    assert d.action is Action.DISPATCH and d.kickstart and d.task_id is None
    assert d.slice_name == "kickstart" and d.estimates_bp == {"short": 50, "weekly": 20} == dict(spec.estimates_bp)


def test_kickstart_never_runs_on_an_empty_queue():
    d = run(KICK, expired(), cands=[])
    assert d.action is Action.WAIT and d.reasons == (Reason.EMPTY_QUEUE,) and not d.kickstart


def test_no_second_kickstart_until_the_short_window_is_active_again():
    st = DurableState(kickstart_fired=True)
    d = run(KICK, expired(), state=st)
    assert d.action is Action.WAIT and not d.kickstart
    active = obs(short_reset=NOW + timedelta(hours=1))
    assert run(KICK, active, state=st).action is Action.DISPATCH  # active: ordinary admission (fired is cleared by the host)


def test_kickstart_needs_the_run_period():
    config = replace(KICK, run_before_weekly_reset_hours=72)
    out = obs(short_reset=NOW - timedelta(minutes=5), weekly_reset=NOW + timedelta(hours=100))
    d = run(config, out)
    assert d.action is Action.WAIT and d.reasons == (Reason.OUTSIDE_RUN_PERIOD,) and d.next_check_at == NOW + timedelta(hours=28)
    inside = obs(short_reset=NOW - timedelta(minutes=5), weekly_reset=NOW + timedelta(hours=72))
    assert run(config, inside).kickstart


def test_kickstart_still_applies_weekly_reserve_and_headroom():
    # weekly headroom = 10000 - 8950 - 1000 = 50: the 100 bp slice does not fit, the 20 bp built-in does
    o = obs(short_reset=NOW - timedelta(minutes=5), weekly=89.5)
    d = run(KICK, o, cands=[task("t", sl(100, 100))])
    assert d.kickstart and d.task_id is None and d.estimates_bp["weekly"] == 20
    full = obs(short_reset=NOW - timedelta(minutes=5), weekly=89.85)  # headroom 15 < 20
    d = run(KICK, full, cands=[task("t", sl(100, 100))])
    assert d.action is Action.WAIT and not d.kickstart
    assert d.reasons == (Reason.INSUFFICIENT_WINDOW,) and d.blocking_windows == ("weekly",)
    exact = obs(short_reset=NOW - timedelta(minutes=5), weekly=89.8)  # headroom exactly 20
    assert run(KICK, exact, cands=[task("t", sl(900, 100))]).kickstart


def test_kickstart_does_not_use_the_idle_reading_for_short_headroom():
    # the expired window reads 97 percent; that must not block the kickstart, but a fresh active one would
    d = run(KICK, expired(), cands=[task("t", sl(100, 100))])
    assert d.kickstart and d.task_id == "t"


def test_expired_short_reset_without_kickstart_keeps_the_refresh_behaviour():
    d = run(cfg(), expired())
    assert d.action is Action.REFRESH_QUOTA and Reason.RESET_DUE in d.reasons


def test_provider_idle_state_counts_without_the_verified_flag():
    o = obs()
    o = replace(o, windows={**o.windows, "short": win("short", 0, None, WindowState.IDLE)})
    assert run(KICK, o).kickstart
    assert run(cfg(), o).reasons == (Reason.IDLE_UNVERIFIED,)  # kickstart off: unchanged


def test_idle_requires_a_fresh_observation():
    stale = QuotaObservation("o1", "default", "1", NOW, NOW, MONO - 100, MONO - 100, expired().windows)
    d = run(KICK, stale)
    assert d.action is Action.READ_QUOTA and Reason.STALE_OBSERVATION in d.reasons


def test_decision_reason_codes_are_stable_strings():
    assert (Reason.OUTSIDE_RUN_PERIOD.value, Reason.BEFORE_SHORT_TAIL.value, Reason.KICKSTART.value) == \
        ("outside_run_period", "before_short_tail", "kickstart")


# ---------------------------------------------------- revalidate and monitor


def test_revalidate_accepts_idle_short_only_for_a_kickstart_claim():
    spec = sl(100, 100)
    o = expired()
    common = dict(claim_day=NOW.astimezone(KICK.tz).date(), claim_policy_revision=KICK.revision)
    st = DurableState()
    assert revalidate_claim(KICK, st, spec, 100, o, NOW, MONO, kickstart=True, **common).ok
    rv = revalidate_claim(KICK, st, spec, 100, o, NOW, MONO, **common)
    assert not rv.ok and Reason.RESET_DUE in rv.reasons


def test_monitor_ignores_an_expired_short_reading_only_when_kickstart_is_enabled():
    base = obs(short=10, short_reset=NOW - timedelta(minutes=5))
    stale_high = obs(short=97, short_reset=NOW - timedelta(minutes=1))
    kw = dict(baseline=base, latest=stale_high, prior_day_charged_bp=0, last_valid_mono=MONO, now_mono=MONO,
              deadline_mono=MONO + 600, stop_requested=False, interrupt_already_requested=False)
    assert monitor(KICK, **kw).action.value == "continue"
    assert monitor(cfg(), **kw).action.value == "request_interrupt"


# -------------------------------------------------------------- config checks


@pytest.mark.parametrize("change", [
    dict(run_before_weekly_reset_hours=0), dict(run_before_weekly_reset_hours=-1),
    dict(run_before_weekly_reset_hours=float("inf")), dict(run_before_weekly_reset_hours=True),
    dict(short_tail_minutes=0.5), dict(short_tail_minutes=300.1), dict(short_tail_minutes=True),
    dict(short_reset_margin_s=-1), dict(short_reset_margin_s=float("nan")),
    dict(kickstart="yes"), dict(kickstart_max_short_bp=0), dict(kickstart_max_short_bp=1.5),
    dict(kickstart_max_short_bp=True),
])
def test_invalid_window_settings_are_rejected(change):
    with pytest.raises(ValueError):
        replace(cfg(), **change)


@pytest.mark.parametrize("change", [
    dict(run_before_weekly_reset_hours=1), dict(run_before_weekly_reset_hours=72.5), dict(short_tail_minutes=1),
    dict(short_tail_minutes=300), dict(short_reset_margin_s=0), dict(kickstart_max_short_bp=1),
])
def test_valid_window_boundaries_are_accepted(change):
    assert replace(cfg(), **change)


def test_window_settings_need_their_windows():
    weekly_only = all_days_profile("Asia/Tokyo", {"weekly": 1000}, weekly_window_key="weekly")
    for change in (dict(kickstart=True), dict(short_tail_minutes=60)):
        with pytest.raises(ValueError):
            replace(weekly_only, **change)
    no_weekly_key = all_days_profile("Asia/Tokyo", {"short": 1000, "weekly": 1000})
    with pytest.raises(ValueError):
        replace(no_weekly_key, run_before_weekly_reset_hours=72)


def test_deepalpha_profile_has_the_agreed_time_window_values():
    d = deepalpha_profile()
    assert d.allowed_days == frozenset(range(7)) and d.reserves_bp == {"short": 1000, "weekly": 1000}
    assert d.daily_cap_bp is None
    assert (d.run_before_weekly_reset_hours, d.short_tail_minutes, d.kickstart, d.kickstart_max_short_bp,
            d.short_reset_margin_s) == (72, 60, True, 300, 60)
