"""Phase 1 acceptance tests (P1.1-P1.5) for allowance_scheduler.core.policy."""

from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from zoneinfo import ZoneInfo

import pytest

from allowance_scheduler.epoch import EpochId
from allowance_scheduler.interfaces import (
    FakeClock,
    QuotaFailureKind,
    QuotaObservation,
    QuotaReadFailure,
    WindowReading,
    WindowState,
    percent_to_bp_ceil,
)
from support.legacy_profile import legacy_deepalpha_profile
from allowance_scheduler.core.policy import (
    Action,
    DurableState,
    MonitorAction,
    MonitorReason,
    PolicyConfig,
    Reason,
    SliceSpec,
    TaskCandidate,
    all_days_profile,
    backoff_delay,
    decide,
    deepalpha_profile,
    effective_priority,
    local_day,
    monitor,
    next_local_day_start,
    revalidate_claim,
)

UTC = timezone.utc
TOKYO = ZoneInfo("Asia/Tokyo")
# Thursday 2026-12-10 12:00 JST (allowed day in the DeepAlpha profile)
THU_NOON = datetime(2026, 12, 10, 12, 0, tzinfo=TOKYO).astimezone(UTC)


def pct(bp: int) -> Decimal:
    return Decimal(bp) / Decimal(100)


def reading(key, used_bp, *, resets_in=3600, now=THU_NOON, epoch="e", state=WindowState.ACTIVE, percent=None):
    p = percent if percent is not None else pct(used_bp)
    return WindowReading(
        key=key, used_percent=p, used_bp=percent_to_bp_ceil(p),
        resets_at=None if state is WindowState.IDLE else now + timedelta(seconds=resets_in),
        duration_mins=300 if key == "short" else 10080,
        epoch_id=None if epoch is None else EpochId(f"{key}-{epoch}", 300 if key == "short" else 10080, 0), state=state,
    )


def obs(short=8800, weekly=6500, *, clock=None, now=THU_NOON, mono=1000.0, oid="o1",
        scope="default", rev="1", windows=None, age=0.0, **kw):
    ws = windows if windows is not None else {
        "short": reading("short", short, now=now, **kw),
        "weekly": reading("weekly", weekly, now=now, **kw),
    }
    return QuotaObservation(
        observation_id=oid, scope_id=scope, mapping_revision=rev,
        requested_at=now, received_at=now, requested_mono=mono - age, received_mono=mono - age,
        windows=ws,
    )


def sl(name="s", short=100, weekly=100):
    return SliceSpec(name, {"short": short, "weekly": weekly})


def task(tid, *slices, prio=50, since=THU_NOON - timedelta(minutes=5), **kw):
    return TaskCandidate(tid, prio, since, slices or (sl(),), **kw)


CFG = legacy_deepalpha_profile()
ST = DurableState()
MONO = 1000.0


def run(cands, o=None, *, cfg=CFG, st=ST, now=THU_NOON, mono=MONO, **kw):
    return decide(cfg, st, cands, o if o is not None else obs(now=now, mono=mono), now, mono, **kw)


# ------------------------------------------------------------ configuration


def test_profiles():
    d = deepalpha_profile()
    assert d.timezone == "Asia/Tokyo" and d.allowed_days == set(range(7))
    assert d.reserves_bp == {"short": 1000, "weekly": 1000} and d.daily_cap_bp is None
    assert (d.run_before_weekly_reset_hours, d.short_tail_minutes, d.short_reset_margin_s) == (72, 60, 60)
    assert d.kickstart is True and d.kickstart_max_short_bp == 300
    legacy = legacy_deepalpha_profile()
    assert legacy.allowed_days == {3, 4, 5, 6} and legacy.reserves_bp == {"short": 1000, "weekly": 2000}
    assert legacy.daily_cap_bp == 2000 and legacy.run_before_weekly_reset_hours is None and not legacy.kickstart
    assert (d.snapshot_max_age_s, d.idle_poll_s, d.active_monitor_interval_s) == (15, 5, 15)
    assert (d.max_capacity_recheck_s, d.backoff_base_s, d.backoff_cap_s) == (300, 5, 300)
    a = all_days_profile("Europe/London", {"short": 500, "weekly": 500})
    assert a.allowed_days == set(range(7)) and a.daily_cap_bp is None


@pytest.mark.parametrize("change", [
    dict(timezone="Mars/Olympus"),
    dict(allowed_days=frozenset()),
    dict(allowed_days={"funday"}),
    dict(allowed_days={7}),
    dict(reserves_bp={"short": -1, "weekly": 0}),
    dict(reserves_bp={"short": 10001, "weekly": 0}),
    dict(reserves_bp={}),
    dict(daily_cap_bp=0),
    dict(daily_cap_bp=10001),
    dict(weekly_window_key=None),  # cap requires mapped weekly
    dict(weekly_window_key="monthly"),
    dict(snapshot_max_age_s=0),
    dict(idle_poll_s=float("inf")),
    dict(active_monitor_interval_s=float("nan")),
    dict(max_capacity_recheck_s=-5),
    dict(backoff_cap_s=1.0),
])
def test_config_rejects(change):
    with pytest.raises(ValueError):
        replace(CFG, **change)


def test_config_accepts_names_and_boundaries():
    c = replace(CFG, allowed_days={"Mon", "thursday"}, reserves_bp={"short": 0, "weekly": 10000}, daily_cap_bp=10000)
    assert c.allowed_days == {0, 3}


def test_slice_and_task_validation():
    with pytest.raises(ValueError):
        SliceSpec("x", {"short": 0, "weekly": 1})
    with pytest.raises(ValueError):
        SliceSpec("x", {"short": 1.5, "weekly": 1})
    with pytest.raises(ValueError):
        TaskCandidate("t", 100, THU_NOON, (sl(),))
    with pytest.raises(ValueError):
        TaskCandidate("t", 5, THU_NOON, ())


# --------------------------------------------------------- P1.1 calendar


def test_weekday_boundary_at_tokyo_midnight():
    wed_last = datetime(2026, 12, 9, 23, 59, 59, tzinfo=TOKYO).astimezone(UTC)
    thu_first = datetime(2026, 12, 10, 0, 0, 0, tzinfo=TOKYO).astimezone(UTC)
    t = [task("a")]
    d = run(t, now=wed_last)
    assert d.action is Action.WAIT and Reason.DISALLOWED_DAY in d.reasons
    assert d.next_check_at == thu_first  # next allowed local day start
    assert local_day(CFG, wed_last) == date(2026, 12, 9)
    d2 = run(t, now=thu_first)
    assert d2.action is Action.DISPATCH and d2.local_day == date(2026, 12, 10)
    # Sunday late -> Monday disallowed; next allowed is Thursday 00:00 JST
    sun = datetime(2026, 12, 13, 23, 59, tzinfo=TOKYO).astimezone(UTC)
    assert run(t, now=sun).action is Action.DISPATCH
    mon = datetime(2026, 12, 14, 0, 0, tzinfo=TOKYO).astimezone(UTC)
    d3 = run(t, now=mon)
    assert Reason.DISALLOWED_DAY in d3.reasons
    assert d3.next_check_at == datetime(2026, 12, 17, 0, 0, tzinfo=TOKYO).astimezone(UTC)


def test_no_read_needed_on_disallowed_day():
    mon = datetime(2026, 12, 14, 12, 0, tzinfo=TOKYO).astimezone(UTC)
    d = decide(CFG, ST, [task("a")], None, mon, MONO)
    assert d.action is Action.WAIT and d.reasons == (Reason.DISALLOWED_DAY,)


def test_dst_transition_day_new_york():
    ny = ZoneInfo("America/New_York")
    cfg = all_days_profile("America/New_York", {"short": 0, "weekly": 0})
    # Spring forward Sun 2026-03-08: 23-hour day.
    sat_late = datetime(2026, 3, 7, 23, 0, tzinfo=ny).astimezone(UTC)
    nxt = next_local_day_start(cfg, sat_late, allowed_only=True)
    assert nxt == datetime(2026, 3, 8, 5, 0, tzinfo=UTC)  # 00:00 EST
    nxt2 = next_local_day_start(cfg, nxt, allowed_only=True)
    assert nxt2 == datetime(2026, 3, 9, 4, 0, tzinfo=UTC)  # 00:00 EDT, 23 h later
    assert nxt2 - nxt == timedelta(hours=23)
    # Fall back Sun 2026-11-01: 25-hour day.
    a = datetime(2026, 11, 1, 0, 0, tzinfo=ny).astimezone(UTC)
    b = next_local_day_start(cfg, a, allowed_only=True)
    assert b - a == timedelta(hours=25)
    assert local_day(cfg, b - timedelta(seconds=1)) == date(2026, 11, 1)
    assert local_day(cfg, b) == date(2026, 11, 2)


def test_dst_disallowed_day_next_check():
    # Only Mondays allowed in New York; Sunday 2026-03-08 noon (EDT) -> Monday 00:00 EDT.
    cfg = replace(all_days_profile("America/New_York", {"short": 0, "weekly": 0}), allowed_days={"mon"})
    ny = ZoneInfo("America/New_York")
    sun_noon = datetime(2026, 3, 8, 12, 0, tzinfo=ny).astimezone(UTC)
    d = decide(cfg, ST, [task("a")], None, sun_noon, MONO)
    assert d.reasons == (Reason.DISALLOWED_DAY,)
    assert d.next_check_at == datetime(2026, 3, 9, 4, 0, tzinfo=UTC)


# ------------------------------------------------- P1.1 reserve / cap bounds


def test_reserve_exact_fits_one_bp_over_blocks():
    # short headroom = 10000-8800-1000 = 200 ; weekly = 10000-6500-2000 = 1500
    assert run([task("a", sl(short=200, weekly=400))]).action is Action.DISPATCH
    d = run([task("a", sl(short=201, weekly=400))])
    assert d.action is Action.WAIT and d.blocking_windows == ("short",)
    assert run([task("a", sl(short=100, weekly=1500))]).action is Action.DISPATCH
    d = run([task("a", sl(short=100, weekly=1501))])
    assert d.blocking_windows == ("weekly",)


def test_cap_exact_fits_one_bp_over_blocks():
    st = DurableState(charged_bp=700, reserved_bp=0)
    o = obs(short=5000, weekly=1000)
    assert run([task("a", sl(weekly=1300))], o, st=st).action is Action.DISPATCH
    d = run([task("a", sl(weekly=1301))], o, st=st)
    assert d.action is Action.WAIT and d.reasons == (Reason.DAILY_CAP,)
    # reservations count too
    st2 = DurableState(charged_bp=500, reserved_bp=200)
    assert run([task("a", sl(weekly=1300))], o, st=st2).action is Action.DISPATCH
    assert run([task("a", sl(weekly=1301))], o, st=st2).reasons == (Reason.DAILY_CAP,)


def test_over_cap_charge_blocks():
    st = DurableState(charged_bp=2300)
    d = run([task("a", sl(weekly=1))], obs(short=5000, weekly=1000), st=st)
    assert d.action is Action.WAIT and d.reasons == (Reason.DAILY_CAP,)
    assert d.next_check_at == datetime(2026, 12, 11, 0, 0, tzinfo=TOKYO).astimezone(UTC)


def test_no_cap_in_all_days_profile():
    cfg = all_days_profile("Asia/Tokyo", {"short": 1000, "weekly": 2000})
    st = DurableState(charged_bp=9999)
    assert run([task("a", sl(weekly=1000))], obs(short=5000, weekly=1000), cfg=cfg, st=st).action is Action.DISPATCH


def test_usage_rounded_up():
    # 87.991% -> 8800 bp (ceil of 8799.1); estimate 201 must not fit (headroom 200)
    o = obs(windows={
        "short": reading("short", 0, percent=Decimal("87.991")),
        "weekly": reading("weekly", 0, percent=Decimal("65")),
    })
    assert o.windows["short"].used_bp == 8800
    assert run([task("a", sl(short=201))], o).blocking_windows == ("short",)
    assert run([task("a", sl(short=200))], o).action is Action.DISPATCH


# ---------------------------------------------------------- P1.2 ranking


def test_worked_example():
    st = DurableState(charged_bp=700)
    a = task("A", sl("s", short=250, weekly=400), prio=80)
    b = task("B", sl("s", short=200, weekly=400), prio=10)
    d = run([b, a], st=st)
    assert d.action is Action.DISPATCH and d.task_id == "B" and d.slice_name == "s"
    assert d.task_blocks["A"] == (Reason.INSUFFICIENT_WINDOW,)
    # A alone waits
    d = run([a], st=st)
    assert d.action is Action.WAIT and d.blocking_windows == ("short",)


def test_blockers_distinguishable():
    short_only = run([task("a", sl(short=300, weekly=100))])
    weekly_only = run([task("a", sl(short=100, weekly=1600))], obs(short=5000, weekly=6500))
    daily_only = run([task("a", sl(short=100, weekly=1000))], obs(short=5000, weekly=1000),
                     st=DurableState(charged_bp=1500))
    assert (short_only.reasons, short_only.blocking_windows) == ((Reason.INSUFFICIENT_WINDOW,), ("short",))
    assert (weekly_only.reasons, weekly_only.blocking_windows) == ((Reason.INSUFFICIENT_WINDOW,), ("weekly",))
    assert (daily_only.reasons, daily_only.blocking_windows) == ((Reason.DAILY_CAP,), ())
    both = run([task("a", sl(short=300, weekly=1600))])
    assert both.blocking_windows == ("short", "weekly")


def test_rank_order_priority_then_waiting_then_id():
    t0 = THU_NOON - timedelta(minutes=30)
    cands = [
        task("c", prio=50, since=t0), task("b", prio=50, since=t0),
        task("a", prio=50, since=t0 + timedelta(minutes=1)), task("z", prio=49, since=t0 - timedelta(days=1)),
    ]
    assert run(cands).task_id == "b"
    assert run([task("hi", prio=51), *cands]).task_id == "hi"
    assert run(cands[2:]).task_id == "a"


def test_first_fitting_slice_in_order_and_no_shrinking():
    big = SliceSpec("big", {"short": 150, "weekly": 400})
    small = SliceSpec("small", {"short": 50, "weekly": 100})
    d = run([task("t", big, small)])
    assert d.slice_name == "big"  # preferred order
    d = run([task("t", SliceSpec("big", {"short": 900, "weekly": 400}), small)])
    assert d.slice_name == "small"
    assert d.estimates_bp == {"short": 50, "weekly": 100}
    d = run([task("t", SliceSpec("only", {"short": 900, "weekly": 400}))])
    assert d.action is Action.WAIT


def test_aging_full_hours_only():
    now = THU_NOON
    low = task("low", prio=10, eligible_wait_s=0, eligible_since=now - timedelta(hours=40, seconds=-1))
    hi = task("hi", prio=50, eligible_since=now)
    assert effective_priority(low, now) == 10 + 39  # 39h59m59s -> 39 full hours
    assert run([low, hi]).task_id == "hi"
    later = now + timedelta(seconds=1)
    low2 = replace(low)
    assert effective_priority(low2, later) == 10 + 40
    # at 40h of wait: 50 vs 50, waiting_since asc decides
    low3 = task("low", prio=10, since=now - timedelta(days=2), eligible_since=now - timedelta(hours=40))
    assert run([hi, low3]).task_id == "low"
    # accumulated seconds count too
    acc = task("acc", prio=10, eligible_wait_s=3600 * 41 - 1, eligible_since=now - timedelta(seconds=1))
    assert effective_priority(acc, now) == 10 + 41


def test_aging_freezes_while_ineligible():
    now = THU_NOON
    t = task("t", prio=10, eligible_wait_s=3600 * 5 + 1800,
             eligible_since=now - timedelta(days=30), dependencies_satisfied=False)
    # ineligible: the running stretch is not counted
    assert effective_priority(t, now, eligible=False) == 15
    # while ineligible it is not chosen even if it would rank first
    other = task("o", prio=11)
    d = run([t, other])
    assert d.task_id == "o"
    # once the store freezes the stretch (eligible_since None), the value stays put
    frozen = replace(t, eligible_since=None, dependencies_satisfied=True)
    assert effective_priority(frozen, now + timedelta(days=30)) == 15


def test_ineligible_tasks_reasons_and_next_check():
    now = THU_NOON
    retry = now + timedelta(seconds=90)
    exp = now + timedelta(seconds=40)
    cands = [task("deps", dependencies_satisfied=False), task("later", retry_at=retry, expires_at=now + timedelta(days=1))]
    d = decide(CFG, ST, cands, None, now, MONO)
    assert d.action is Action.WAIT and d.reasons == (Reason.DEPENDENCIES_OR_RETRY,)
    assert d.next_check_at == retry
    d = decide(CFG, ST, [task("x", retry_at=retry, expires_at=exp)], None, now, MONO)
    assert d.next_check_at == exp
    d = decide(CFG, ST, [task("x", expires_at=now)], None, now, MONO)
    assert d.reasons == (Reason.TASK_EXPIRED,)


def test_empty_queue_needs_no_read():
    d = decide(CFG, ST, [], None, THU_NOON, MONO)
    assert d.action is Action.WAIT and d.reasons == (Reason.EMPTY_QUEUE,)
    assert d.next_check_at == THU_NOON + timedelta(seconds=5)


def test_retry_due_at_exactly_now_is_eligible():
    d = decide(CFG, ST, [task("x", retry_at=THU_NOON)], None, THU_NOON, MONO)
    assert d.action is Action.READ_QUOTA and d.reasons == (Reason.NO_OBSERVATION,)


def test_never_fits_static_rules():
    # weekly estimate larger than 10000-2000 reserve, and larger than the cap
    d = decide(CFG, ST, [task("x", sl(weekly=8001))], None, THU_NOON, MONO)
    assert d.action is Action.WAIT and d.reasons == (Reason.NEVER_FITS,) and d.never_fit_task_ids == ("x",)
    d = decide(CFG, ST, [task("x", sl(weekly=2001))], None, THU_NOON, MONO)  # > cap 2000
    assert d.reasons == (Reason.NEVER_FITS,)
    d = decide(CFG, ST, [task("x", sl(short=9001))], None, THU_NOON, MONO)
    assert d.reasons == (Reason.NEVER_FITS,)
    # with a never-fitting task and a fitting one: fitting one is read/dispatched
    d = run([task("x", sl(weekly=2001)), task("y", prio=1)])
    assert d.task_id == "y" and d.never_fit_task_ids == ("x",)
    # a slice missing a governing window can never fit
    bad = TaskCandidate("m", 1, THU_NOON, (SliceSpec("s", {"short": 5}),))
    assert decide(CFG, ST, [bad], None, THU_NOON, MONO).reasons == (Reason.NEVER_FITS,)
    # one fitting slice among impossible ones is not "never"
    d = run([task("x", sl("huge", weekly=2001), sl("ok", weekly=100))])
    assert d.slice_name == "ok"


# ------------------------------------------------- admission step 1 refusals


@pytest.mark.parametrize("state,reason,action", [
    (DurableState(stopped=True), Reason.STOPPED, Action.REFUSE),
    (DurableState(paused=True), Reason.PAUSED, Action.REFUSE),
    (DurableState(outstanding_attempt_id="att"), Reason.ATTEMPT_OUTSTANDING, Action.REFUSE),
    (DurableState(scope_verified=False), Reason.SCOPE_UNVERIFIED, Action.REFUSE),
    (DurableState(provider_retry_until=THU_NOON + timedelta(seconds=120)), Reason.PROVIDER_RETRY_DEADLINE, Action.WAIT),
    (DurableState(ledger_day=date(2026, 12, 9)), Reason.LEDGER_DAY_MISMATCH, Action.REFUSE),
])
def test_refusals_need_no_read(state, reason, action):
    d = decide(CFG, state, [task("a")], None, THU_NOON, MONO)
    assert d.action is action and reason in d.reasons
    d2 = decide(CFG, state, [task("a")], obs(), THU_NOON, MONO)
    assert d2.action is action and d2.task_id is None


def test_provider_retry_deadline_is_lower_bound():
    until = THU_NOON + timedelta(seconds=120)
    st = DurableState(provider_retry_until=until)
    d = decide(CFG, st, [task("a")], None, THU_NOON, MONO)
    assert d.next_check_at == until
    # past deadline no longer refuses
    d = decide(CFG, st, [task("a")], None, until, MONO)
    assert d.action is Action.READ_QUOTA
    # lower bound beats earlier events (task retry earlier than deadline)
    st2 = DurableState(provider_retry_until=until)
    d = decide(CFG, st2, [task("a", retry_at=THU_NOON + timedelta(seconds=10))], None, THU_NOON, MONO)
    assert d.next_check_at == until


def test_failure_with_retry_at_lower_bound_and_backoff():
    f = QuotaReadFailure(QuotaFailureKind.RATE_LIMITED, "default", THU_NOON, THU_NOON,
                         retry_at=THU_NOON + timedelta(seconds=600))
    d = run([task("a")], f)
    assert d.action is Action.WAIT and d.reasons == (Reason.QUOTA_READ_FAILED,)
    assert d.next_check_at == THU_NOON + timedelta(seconds=600)
    f2 = replace(f, kind=QuotaFailureKind.TRANSPORT, retry_at=None)
    d = run([task("a")], f2, st=DurableState(consecutive_read_failures=2))
    assert d.next_check_at == THU_NOON + timedelta(seconds=20)
    d = run([task("a")], replace(f2, kind=QuotaFailureKind.MAPPING_MISMATCH))
    assert d.action is Action.REFUSE and d.reasons == (Reason.MAPPING_MISMATCH,)


# ------------------------------------------------------- P1.3 snapshot rules


def test_stale_by_monotonic_age():
    assert run([task("a")], obs(age=15.0)).action is Action.DISPATCH  # exactly at budget
    d = run([task("a")], obs(age=15.001))
    assert d.action is Action.READ_QUOTA and d.reasons == (Reason.STALE_OBSERVATION,) and d.task_id is None
    # request fresh but response old is impossible; response fresh but request stale:
    o = replace(obs(), requested_mono=MONO - 16.0, received_mono=MONO - 1.0)
    assert run([task("a")], o).reasons == (Reason.STALE_OBSERVATION,)
    # wall clock does not matter: same wall time, monotonic old
    o = obs(age=100)
    assert run([task("a")], o, now=THU_NOON).action is Action.READ_QUOTA


def test_observation_from_the_future_is_invalid():
    o = obs(mono=MONO + 5)
    d = run([task("a")], o)
    assert d.action is Action.WAIT and d.reasons == (Reason.INVALID_OBSERVATION,)


def test_missing_window():
    o = obs(windows={"short": reading("short", 5000)})
    d = run([task("a")], o)
    assert d.action is Action.WAIT and Reason.MISSING_WINDOW in d.reasons and d.task_id is None


def test_mismapped_scope_and_revision():
    for kw in (dict(scope="other"), dict(rev="2")):
        d = run([task("a")], obs(**kw))
        assert d.action is Action.REFUSE and d.reasons == (Reason.MAPPING_MISMATCH,)


def test_invalid_active_window_without_reset():
    w = WindowReading("short", Decimal("10"), 1000, None, 300, "e", WindowState.ACTIVE)
    o = obs(windows={"short": w, "weekly": reading("weekly", 100)})
    assert run([task("a")], o).reasons == (Reason.INVALID_OBSERVATION,)


def test_expired_reset_requires_refresh_then_recovery_dispatches():
    now = THU_NOON
    stale_reset = obs(short=9500, weekly=1000, now=now - timedelta(hours=1), resets_in=3600)  # resets_at == now
    stale_reset = replace(stale_reset, requested_mono=MONO, received_mono=MONO)
    d = run([task("a")], stale_reset, now=now)
    assert d.action is Action.REFRESH_QUOTA and d.reasons == (Reason.RESET_DUE,) and d.task_id is None
    assert d.next_check_at > now
    # backoff applies when the response stays unchanged
    d1 = run([task("a")], stale_reset, now=now, st=DurableState(consecutive_read_failures=3), rng_value=0.0)
    assert d1.next_check_at == now + timedelta(seconds=40)
    # fresh recovery observation -> dispatch immediately
    fresh = obs(short=0, weekly=0, now=now, epoch="e2")
    assert run([task("a")], fresh, now=now).action is Action.DISPATCH


def test_idle_window_blocked_unless_verified():
    idle = {"short": reading("short", 0, state=WindowState.IDLE, epoch=None), "weekly": reading("weekly", 1000)}
    d = run([task("a")], obs(windows=idle))
    assert d.action is Action.WAIT and d.reasons == (Reason.IDLE_UNVERIFIED,)
    cfg = replace(CFG, idle_rule_verified=True)
    assert run([task("a")], obs(windows=idle), cfg=cfg).action is Action.DISPATCH


def test_read_requested_when_runnable_and_no_observation():
    d = decide(CFG, ST, [task("a")], None, THU_NOON, MONO)
    assert d.action is Action.READ_QUOTA and d.task_id is None and d.next_check_at > THU_NOON


# ----------------------------------------------------- P1.4 next-check / wake


def test_next_check_includes_reset_midnight_and_capacity_recheck():
    # short blocked, reset in 100 s -> earlier than 300 s recheck
    o = obs(short=9500, weekly=1000, resets_in=100)
    d = run([task("a", sl(short=300))], o)
    assert d.blocking_windows == ("short",)
    assert d.next_check_at == THU_NOON + timedelta(seconds=100)
    # reset beyond 300 s -> capacity recheck interval caps it
    o = obs(short=9500, weekly=1000, resets_in=9000)
    d = run([task("a", sl(short=300))], o)
    assert d.next_check_at == THU_NOON + timedelta(seconds=300)
    # task retry sooner than both
    o = obs(short=9500, weekly=1000, resets_in=9000)
    t = task("a", sl(short=300), retry_at=THU_NOON + timedelta(seconds=30))
    # retry in the future makes the task ineligible: no read, retry event reported
    d = decide(CFG, ST, [t], o, THU_NOON, MONO)
    assert d.next_check_at == THU_NOON + timedelta(seconds=30)


def test_daily_cap_wait_ends_at_next_allowed_midnight_even_if_sat_to_mon():
    # Sunday: next allowed day is the following Thursday
    sun = datetime(2026, 12, 13, 12, 0, tzinfo=TOKYO).astimezone(UTC)
    o = obs(short=5000, weekly=1000, now=sun)
    d = run([task("a", sl(weekly=500))], o, now=sun, st=DurableState(charged_bp=1800))
    assert d.reasons == (Reason.DAILY_CAP,)
    assert d.next_check_at == datetime(2026, 12, 17, 0, 0, tzinfo=TOKYO).astimezone(UTC)


def test_next_check_always_strictly_after_now_and_no_hot_loop():
    clock = FakeClock(THU_NOON)
    scenarios = [
        ([], None, ST),
        ([task("a")], None, ST),
        ([task("a", sl(short=300))], obs(short=9500, weekly=1000, resets_in=1), ST),
        ([task("a")], None, DurableState(paused=True)),
        ([task("a")], obs(age=99), ST),
        ([task("a", sl(weekly=1))], obs(short=5000, weekly=1000), DurableState(charged_bp=2000)),
    ]
    for cands, o, st in scenarios:
        d = decide(CFG, st, cands, o, clock.now(), clock.monotonic())
        assert d.next_check_at > clock.now()
    # a due provider reset whose response did not change: successive refresh points grow, never "now"
    stale = replace(obs(now=THU_NOON - timedelta(hours=1), resets_in=3600), requested_mono=MONO, received_mono=MONO)
    last = None
    for n in range(8):
        d = decide(CFG, DurableState(consecutive_read_failures=n), [task("a")], stale, THU_NOON, MONO)
        gap = (d.next_check_at - THU_NOON).total_seconds()
        assert 5 <= gap <= 300 and (last is None or gap >= last)
        last = gap
    assert last == 300


def test_reevaluation_events_change_decision_without_duplicates():
    # queue insertion
    assert decide(CFG, ST, [], None, THU_NOON, MONO).action is Action.WAIT
    assert decide(CFG, ST, [task("n")], None, THU_NOON, MONO).action is Action.READ_QUOTA
    # pause then resume; outstanding attempt blocks a second admission
    assert decide(CFG, DurableState(paused=True), [task("n")], obs(), THU_NOON, MONO).action is Action.REFUSE
    assert run([task("n")]).action is Action.DISPATCH
    d = run([task("n")], st=DurableState(outstanding_attempt_id="att-1"))
    assert d.action is Action.REFUSE and d.task_id is None
    # day change
    wed = datetime(2026, 12, 9, 12, 0, tzinfo=TOKYO).astimezone(UTC)
    assert run([task("n")], now=wed).action is Action.WAIT
    # decide is deterministic/pure
    assert run([task("n")]) == run([task("n")])


def test_backoff_delay():
    assert backoff_delay(0, 0.0) == 5.0
    assert backoff_delay(1, 0.0) == 10.0
    assert backoff_delay(0, 0.999999) < 7.5
    assert backoff_delay(2, 0.5) == pytest.approx(25.0)
    assert backoff_delay(50, 0.99) == 300.0
    prev = 0
    for n in range(12):
        v = backoff_delay(n, 0.3)
        assert 5 <= v <= 300 and v >= prev
        prev = v
    with pytest.raises(ValueError):
        backoff_delay(1, 1.0)
    with pytest.raises(ValueError):
        backoff_delay(-1, 0.0)


# -------------------------------------------------------- step 5 revalidation


def test_revalidate_claim_excludes_own_reservation():
    spec = sl(short=100, weekly=1300)
    # ledger: 700 charged + 1300 own reservation = 2000 reserved overall
    st = DurableState(charged_bp=700, reserved_bp=1300, outstanding_attempt_id="att")
    o = obs(short=5000, weekly=1000)
    r = revalidate_claim(CFG, st, spec, 1300, o, THU_NOON, MONO,
                         claim_day=date(2026, 12, 10), claim_policy_revision=CFG.revision)
    assert r.ok and r.reasons == ()
    # one bp over the cap once own reservation excluded
    r = revalidate_claim(CFG, st, sl(weekly=1301), 1300, o, THU_NOON, MONO,
                         claim_day=date(2026, 12, 10), claim_policy_revision=CFG.revision)
    assert not r.ok and r.reasons == (Reason.DAILY_CAP,)
    # other reservations still count
    st2 = replace(st, reserved_bp=1301)
    r = revalidate_claim(CFG, st2, spec, 1300, o, THU_NOON, MONO,
                         claim_day=date(2026, 12, 10), claim_policy_revision=CFG.revision)
    assert not r.ok


def test_revalidate_claim_failures():
    spec = sl(short=100, weekly=100)
    st = DurableState(outstanding_attempt_id="att", reserved_bp=100)
    kw = dict(claim_day=date(2026, 12, 10), claim_policy_revision=CFG.revision)
    ok = revalidate_claim(CFG, st, spec, 100, obs(), THU_NOON, MONO, **kw)
    assert ok.ok
    r = revalidate_claim(CFG, st, spec, 100, obs(age=20), THU_NOON, MONO, **kw)
    assert Reason.STALE_OBSERVATION in r.reasons and not r.ok
    r = revalidate_claim(CFG, st, spec, 100, obs(), THU_NOON, MONO, claim_day=date(2026, 12, 10),
                         claim_policy_revision="old")
    assert r.reasons == (Reason.POLICY_REVISION_CHANGED,)
    fri_after_midnight = datetime(2026, 12, 11, 0, 0, 1, tzinfo=TOKYO).astimezone(UTC)
    r = revalidate_claim(CFG, st, spec, 100, obs(now=fri_after_midnight), fri_after_midnight, MONO, **kw)
    assert Reason.DAY_CHANGED in r.reasons
    wed = datetime(2026, 12, 9, 12, 0, tzinfo=TOKYO).astimezone(UTC)
    r = revalidate_claim(CFG, st, spec, 100, obs(now=wed), wed, MONO, claim_day=date(2026, 12, 9),
                         claim_policy_revision=CFG.revision)
    assert Reason.DISALLOWED_DAY in r.reasons
    r = revalidate_claim(CFG, st, sl(short=300), 100, obs(), THU_NOON, MONO, **kw)
    assert r.reasons == (Reason.INSUFFICIENT_WINDOW,) and r.blocking_windows == ("short",)
    r = revalidate_claim(CFG, st, spec, 100, obs(scope="x"), THU_NOON, MONO, **kw)
    assert Reason.MAPPING_MISMATCH in r.reasons
    r = revalidate_claim(CFG, replace(st, paused=True), spec, 100, obs(), THU_NOON, MONO, **kw)
    assert Reason.PAUSED in r.reasons
    expired = replace(obs(now=THU_NOON - timedelta(hours=2), resets_in=3600))
    expired = replace(expired, requested_mono=MONO, received_mono=MONO)
    r = revalidate_claim(CFG, st, spec, 100, expired, THU_NOON, MONO, **kw)
    assert Reason.RESET_DUE in r.reasons


# ------------------------------------------------------------ P1.5 monitor


BASE = obs(short=5000, weekly=1000, mono=1000.0)


def mon(latest, *, now_mono=1015.0, last_valid=1000.0, deadline=2000.0, stop=False, requested=False,
        prior=0, cfg=CFG):
    return monitor(cfg, baseline=BASE, latest=latest, prior_day_charged_bp=prior,
                   last_valid_mono=last_valid, now_mono=now_mono, deadline_mono=deadline,
                   stop_requested=stop, interrupt_already_requested=requested)


def latest(short=5100, weekly=1100, *, mono=1015.0, epoch="e", **kw):
    return obs(short=short, weekly=weekly, mono=mono, epoch=epoch, oid="o2", **kw)


def test_monitor_continues_normally():
    m = mon(latest())
    assert m.action is MonitorAction.CONTINUE and m.attempt_outstanding
    assert 1015.0 < m.next_check_mono <= 1030.0


def test_monitor_short_reserve_reached():
    # reserve 1000 => reached when used >= 9000
    assert mon(latest(short=8999)).action is MonitorAction.CONTINUE
    m = mon(latest(short=9000))
    assert m.action is MonitorAction.REQUEST_INTERRUPT and m.reasons == (MonitorReason.RESERVE_REACHED,)


def test_monitor_weekly_reserve_and_exhaustion():
    m = mon(latest(weekly=8000))
    assert MonitorReason.RESERVE_REACHED in m.reasons
    m = mon(latest(weekly=10000))
    assert MonitorReason.QUOTA_EXHAUSTED in m.reasons
    f = QuotaReadFailure(QuotaFailureKind.INSUFFICIENT_ALLOWANCE, "default", THU_NOON, THU_NOON)
    m = mon(f)
    assert m.action is MonitorAction.REQUEST_INTERRUPT and MonitorReason.QUOTA_EXHAUSTED in m.reasons


def test_monitor_daily_cap_prior_plus_delta():
    # baseline weekly 1000; latest 1500 => delta 500; prior 1500 => 2000 reached
    assert mon(latest(weekly=1499), prior=1500).action is MonitorAction.CONTINUE
    m = mon(latest(weekly=1500), prior=1500)
    assert m.reasons == (MonitorReason.DAILY_CAP_REACHED,)
    # delta uses exact decimals: 10.00 -> 10.001 is 1 bp (ceil), not 0
    w = {"short": reading("short", 5000),
         "weekly": reading("weekly", 0, percent=Decimal("10.001"))}
    m = mon(obs(windows=w, mono=1015.0), prior=1999)
    assert m.reasons == (MonitorReason.DAILY_CAP_REACHED,)
    # without a cap nothing triggers
    cfg = all_days_profile("Asia/Tokyo", {"short": 1000, "weekly": 2000}, weekly_window_key="weekly")
    assert mon(latest(weekly=3000), prior=9000, cfg=cfg).action is MonitorAction.CONTINUE


def test_monitor_cap_only_same_epoch_reset_requests_interrupt():
    m = mon(latest(weekly=200, epoch="new"), prior=1900)  # usage dropped: natural reset
    assert m.action is MonitorAction.REQUEST_INTERRUPT
    assert m.reasons == (MonitorReason.RESET_ATTRIBUTION_LOST,)


def test_monitor_short_window_reset_alone_does_not_interrupt():
    w = {"short": reading("short", 100, epoch="new-short"), "weekly": reading("weekly", 1100)}
    assert mon(obs(windows=w, mono=1015.0)).action is MonitorAction.CONTINUE


def test_monitor_observation_loss_beyond_budget():
    f = QuotaReadFailure(QuotaFailureKind.TRANSPORT, "default", THU_NOON, THU_NOON)
    m = mon(f, now_mono=1020.0)  # 20 s since last valid: inside the 30 s budget
    assert m.action is MonitorAction.CONTINUE and m.read_needed
    m = mon(f, now_mono=1030.0)
    assert m.action is MonitorAction.CONTINUE
    m = mon(f, now_mono=1030.5)
    assert m.action is MonitorAction.REQUEST_INTERRUPT and m.reasons == (MonitorReason.OBSERVATION_LOST,)
    # stale latest counts as lost; no reading at all too
    assert mon(latest(mono=1000.0), now_mono=1031.0).reasons == (MonitorReason.OBSERVATION_LOST,)
    assert mon(None, now_mono=1031.0).reasons == (MonitorReason.OBSERVATION_LOST,)
    # unknown weekly epoch cannot refresh the budget
    unk = obs(short=5100, weekly=1100, mono=1030.0, epoch=None)
    assert mon(unk, now_mono=1031.0).reasons == (MonitorReason.OBSERVATION_LOST,)
    # a valid read within budget resets the clock
    assert mon(latest(mono=1040.0), now_mono=1041.0, last_valid=1000.0).action is MonitorAction.CONTINUE


def test_monitor_mismapped_observation_is_not_valid():
    bad = obs(short=9900, weekly=9900, mono=1015.0, scope="other")
    assert mon(bad).action is MonitorAction.CONTINUE  # ignored, within loss budget
    assert mon(bad, now_mono=1031.0).reasons == (MonitorReason.OBSERVATION_LOST,)


def test_monitor_deadline_and_stop():
    assert mon(latest(mono=2000.0), now_mono=2000.0, last_valid=2000.0).reasons == (MonitorReason.DEADLINE,)
    assert mon(latest(), now_mono=1999.9, last_valid=1999.0).action is MonitorAction.CONTINUE
    m = mon(latest(), stop=True)
    assert m.action is MonitorAction.REQUEST_INTERRUPT and m.reasons == (MonitorReason.STOP_REQUESTED,)
    m = mon(latest(), stop=True, now_mono=2500.0, last_valid=2499.0)
    assert set(m.reasons) == {MonitorReason.STOP_REQUESTED, MonitorReason.DEADLINE}


def test_monitor_interrupt_once_and_never_resolves():
    first = mon(latest(short=9500))
    assert first.action is MonitorAction.REQUEST_INTERRUPT
    for lt in (latest(short=9500), latest(short=9999), None):
        again = mon(lt, requested=True, stop=True, now_mono=5000.0)
        assert again.action is MonitorAction.AWAIT_OUTCOME
        assert again.reasons == (MonitorReason.INTERRUPT_PENDING,)
        assert again.attempt_outstanding is True
    assert first.attempt_outstanding is True
    # even a healthy reading after an interrupt request does not resolve or re-request
    healthy = mon(latest(), requested=True)
    assert healthy.action is MonitorAction.AWAIT_OUTCOME and healthy.attempt_outstanding
