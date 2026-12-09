"""Admission: the dispatch decision (`decide`), ranking, headroom and the pre-send re-check.
Public: decide, revalidate_claim, check_observation. Imports only core, interfaces and epoch.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Mapping, Sequence

from ...interfaces import (
    FULL_BP,
    QuotaFailureKind,
    QuotaObservation,
    QuotaReadFailure,
    WindowReading,
    WindowState,
    require_utc,
)
from .calendar import backoff_delay, day_allowed, local_day, next_local_day_start
from .config import KICKSTART_SLICE_NAME, SHORT_KEY, PolicyConfig
from .observation import inspect_observation, short_idle
from .types import Action, Decision, DurableState, Reason, SliceSpec, TaskCandidate

_UTC = timezone.utc
_MIN_GAP = timedelta(seconds=1)  # safety clamp: next check is always > now
_KICKSTART_ESTIMATES = {"short": 50, "weekly": 20}  # small fixed estimates (bp) of the built-in turn

# ------------------------------------------------------------- observations

_ACTION_ORDER = [Action.REFUSE, Action.WAIT, Action.READ_QUOTA, Action.REFRESH_QUOTA]


@dataclass(frozen=True)
class ObsCheck:
    reasons: tuple[Reason, ...]
    action: Action | None  # None: usable for admission


def kickstart_slice(config: PolicyConfig) -> SliceSpec:
    """The built-in `window-kickstart` slice: small fixed estimates for every governing window."""
    return SliceSpec(KICKSTART_SLICE_NAME, {k: _KICKSTART_ESTIMATES.get(k, 50) for k in config.window_keys})


def turn_deadline_cap(config: PolicyConfig, observation: QuotaObservation) -> datetime | None:
    """Latest instant a turn admitted on `observation` may run: short reset minus the margin.

    Only while the tail rule is active (configured, short window ACTIVE with a future reset). The host
    takes the earlier of this and the normal turn deadline; it may lie before `now` (dispatch still allowed).
    """
    if config.short_tail_minutes is None:
        return None
    short = observation.windows.get(SHORT_KEY)
    if short is None or short.state is not WindowState.ACTIVE or short.resets_at is None or short_idle(short, observation):
        return None
    return short.resets_at - timedelta(seconds=config.short_reset_margin_s)


def run_period_start(config: PolicyConfig, weekly_resets_at: datetime) -> datetime:
    assert config.run_before_weekly_reset_hours is not None
    return weekly_resets_at - timedelta(hours=config.run_before_weekly_reset_hours)


def check_observation(config: PolicyConfig, obs: QuotaObservation, now_utc: datetime, now_mono: float, *,
                      allow_short_idle: bool = False) -> ObsCheck:
    """Step 2 checks. `action` is the strongest consequence among the reasons.

    `allow_short_idle`: an idle short reading (see `short_idle`) is not a RESET_DUE / IDLE_UNVERIFIED problem;
    the kickstart path handles it.
    """
    reasons: list[Reason] = []
    action: Action | None = None

    def add(reason: Reason, act: Action) -> None:
        nonlocal action
        if reason not in reasons:
            reasons.append(reason)
        if action is None or _ACTION_ORDER.index(act) < _ACTION_ORDER.index(action):
            action = act

    found = inspect_observation(config, obs, now_mono)
    if found.mapping_mismatch:
        add(Reason.MAPPING_MISMATCH, Action.REFUSE)
    for _key, kind in found.window_problems:
        add(Reason.MISSING_WINDOW if kind == "missing" else Reason.INVALID_OBSERVATION, Action.WAIT)
    if found.clock_skew:
        add(Reason.INVALID_OBSERVATION, Action.WAIT)
    elif found.stale:
        add(Reason.STALE_OBSERVATION, Action.READ_QUOTA)
    for key in config.window_keys:
        reading = obs.windows.get(key)
        if reading is None:
            continue
        if allow_short_idle and key == SHORT_KEY and short_idle(reading, obs):
            continue
        if reading.state is WindowState.ACTIVE and reading.resets_at is not None and reading.resets_at <= now_utc:
            add(Reason.RESET_DUE, Action.REFRESH_QUOTA)
        if reading.state is WindowState.IDLE and not config.idle_rule_verified:
            add(Reason.IDLE_UNVERIFIED, Action.WAIT)
    return ObsCheck(tuple(reasons), action)


# ----------------------------------------------------------------- headroom


def _weekly_key(config: PolicyConfig) -> str:
    """The weekly window key; PolicyConfig validation guarantees it whenever a rule needs it."""
    assert config.weekly_window_key is not None
    return config.weekly_window_key


def _daily_headroom(config: PolicyConfig, state: DurableState, own_reservation_bp: int = 0) -> int | None:
    if config.daily_cap_bp is None:
        return None
    return config.daily_cap_bp - state.charged_bp - (state.reserved_bp - own_reservation_bp)


def _statically_impossible(config: PolicyConfig, spec: SliceSpec) -> bool:
    """True when local rules alone prevent this slice from ever fitting."""
    for key in config.window_keys:
        est = spec.estimates_bp.get(key)
        if est is None or est > FULL_BP - config.reserves_bp[key]:
            return True
    if config.daily_cap_bp is not None and spec.estimates_bp[_weekly_key(config)] > config.daily_cap_bp:
        return True
    return False


def _slice_blockers(
    config: PolicyConfig, spec: SliceSpec, windows: Mapping[str, WindowReading], daily_headroom: int | None
) -> tuple[list[str], bool]:
    short = [
        key for key in config.window_keys
        if spec.estimates_bp[key] > FULL_BP - windows[key].used_bp - config.reserves_bp[key]
    ]
    daily = daily_headroom is not None and spec.estimates_bp[_weekly_key(config)] > daily_headroom
    return short, daily


def effective_priority(task: TaskCandidate, now_utc: datetime, eligible: bool = True) -> int:
    """Base priority plus one point per FULL hour of eligible wait (frozen while ineligible)."""
    waited = task.eligible_wait_s
    if eligible and task.eligible_since is not None and now_utc > task.eligible_since:
        waited += (now_utc - task.eligible_since).total_seconds()
    return task.base_priority + int(waited // 3600)


# ------------------------------------------------------------------- decide


def _finish(now_utc: datetime, events: Sequence[datetime], *, fallback_s: float, lower_bound: datetime | None = None) -> datetime:
    future = [e for e in events if e > now_utc]
    nxt = min(future) if future else now_utc + timedelta(seconds=fallback_s)
    if lower_bound is not None and lower_bound > nxt:
        nxt = lower_bound
    if nxt <= now_utc:
        nxt = now_utc + _MIN_GAP
    return nxt


def _task_events(candidates: Sequence[TaskCandidate]) -> list[datetime]:
    events: list[datetime] = []
    for c in candidates:
        if c.retry_at is not None:
            events.append(c.retry_at)
        if c.expires_at is not None:
            events.append(c.expires_at)
    return events


def _control_reasons(config: PolicyConfig, state: DurableState, now_utc: datetime, *, own_attempt: bool = False) -> list[Reason]:
    reasons: list[Reason] = []
    if state.stopped:
        reasons.append(Reason.STOPPED)
    if state.paused:
        reasons.append(Reason.PAUSED)
    if state.outstanding_attempt_id is not None and not own_attempt:
        reasons.append(Reason.ATTEMPT_OUTSTANDING)
    if not state.scope_verified:
        reasons.append(Reason.SCOPE_UNVERIFIED)
    if state.provider_retry_until is not None and state.provider_retry_until > now_utc:
        reasons.append(Reason.PROVIDER_RETRY_DEADLINE)
    if not day_allowed(config, now_utc):
        reasons.append(Reason.DISALLOWED_DAY)
    if config.daily_cap_bp is not None and state.ledger_day is not None and state.ledger_day != local_day(config, now_utc):
        reasons.append(Reason.LEDGER_DAY_MISMATCH)
    return reasons


_HARD = {Reason.STOPPED, Reason.PAUSED, Reason.ATTEMPT_OUTSTANDING, Reason.SCOPE_UNVERIFIED, Reason.LEDGER_DAY_MISMATCH}

_FAILURE_REASON = {
    QuotaFailureKind.MAPPING_MISMATCH: (Reason.MAPPING_MISMATCH, Action.REFUSE),
    QuotaFailureKind.MISSING_WINDOW: (Reason.MISSING_WINDOW, Action.WAIT),
    QuotaFailureKind.INVALID_VALUE: (Reason.INVALID_OBSERVATION, Action.WAIT),
    QuotaFailureKind.IDENTITY_CHANGED: (Reason.SCOPE_UNVERIFIED, Action.REFUSE),
}


def decide(
    config: PolicyConfig,
    state: DurableState,
    candidates: Sequence[TaskCandidate],
    observation: QuotaObservation | QuotaReadFailure | None,
    now_utc: datetime,
    now_mono: float,
    *,
    rng_value: float = 0.0,
) -> Decision:
    """Admission steps 1-4. Pass `observation=None` to learn whether a read is needed.

    `next_check_at` semantics: for WAIT/REFUSE the earliest event that can change the
    outcome; for READ_QUOTA/REFRESH_QUOTA the retry point if the read does not happen
    (backoff when `consecutive_read_failures` > 0 or a due reset is unchanged);
    for DISPATCH the next monitor tick.
    """
    require_utc(now_utc)
    day = local_day(config, now_utc)
    pu = state.provider_retry_until
    retry_floor = pu if pu is not None and pu > now_utc else None

    def out(action, reasons, events, fallback_s, *, lower=None, **kw) -> Decision:
        bound = retry_floor
        if lower is not None and (bound is None or lower > bound):
            bound = lower
        return Decision(
            action=action,
            policy_revision=config.revision,
            reasons=tuple(reasons),
            next_check_at=_finish(now_utc, events, fallback_s=fallback_s, lower_bound=bound),
            local_day=day,
            **kw,
        )

    base_events = _task_events(candidates)
    backoff_s = backoff_delay(state.consecutive_read_failures, rng_value,
                              base_s=config.backoff_base_s, cap_s=config.backoff_cap_s)

    # ---- step 1: refusals that need no provider read
    reasons = _control_reasons(config, state, now_utc)
    events = list(base_events)
    if Reason.DISALLOWED_DAY in reasons:
        events.append(next_local_day_start(config, now_utc, allowed_only=True))
    if retry_floor is not None:
        events.append(retry_floor)

    eligible: list[TaskCandidate] = []
    if not candidates:
        reasons.append(Reason.EMPTY_QUEUE)
    else:
        saw_wait = saw_expired = False
        for c in candidates:
            if c.expires_at is not None and c.expires_at <= now_utc:
                saw_expired = True
            elif not c.dependencies_satisfied or (c.retry_at is not None and c.retry_at > now_utc):
                saw_wait = True
            else:
                eligible.append(c)
        if not eligible:
            if saw_wait:
                reasons.append(Reason.DEPENDENCIES_OR_RETRY)
            if saw_expired:
                reasons.append(Reason.TASK_EXPIRED)
    if reasons:
        return out(Action.REFUSE if _HARD & set(reasons) else Action.WAIT, reasons, events, config.idle_poll_s)

    # ---- static impossibility needs no read either
    live = [c for c in eligible if not all(_statically_impossible(config, s) for s in c.slices)]
    never = tuple(sorted(c.task_id for c in eligible if c not in live))
    if not live:
        return out(Action.WAIT, [Reason.NEVER_FITS], events, config.idle_poll_s, never_fit_task_ids=never)

    # ---- something could run: a quota read is required
    if observation is None:
        return out(Action.READ_QUOTA, [Reason.NO_OBSERVATION], [], config.idle_poll_s, never_fit_task_ids=never)

    if isinstance(observation, QuotaReadFailure):
        reason, action = _FAILURE_REASON.get(observation.kind, (Reason.QUOTA_READ_FAILED, Action.WAIT))
        return out(action, [reason], [], backoff_s, lower=observation.retry_at, never_fit_task_ids=never)

    # ---- step 2: observation validity
    check = check_observation(config, observation, now_utc, now_mono, allow_short_idle=config.kickstart)
    if check.action is not None:
        fallback = config.idle_poll_s if check.action is Action.READ_QUOTA else backoff_s
        return out(check.action, check.reasons, [], fallback,
                   observation_id=observation.observation_id, never_fit_task_ids=never)

    # ---- time-window constraints: run period (weekly tail), then short-window tail / kickstart
    if config.run_before_weekly_reset_hours is not None:
        weekly = observation.windows[_weekly_key(config)]
        if weekly.resets_at is None:  # an IDLE weekly reading carries no reset time: the period is unknown
            return out(Action.WAIT, [Reason.INVALID_OBSERVATION], [], backoff_s,
                       observation_id=observation.observation_id, never_fit_task_ids=never)
        start = run_period_start(config, weekly.resets_at)
        if now_utc < start:
            return out(Action.WAIT, [Reason.OUTSIDE_RUN_PERIOD], [start], config.idle_poll_s,
                       observation_id=observation.observation_id, never_fit_task_ids=never)
    short = observation.windows.get(SHORT_KEY)
    daily = _daily_headroom(config, state)
    ranked = sorted(live, key=lambda c: (-effective_priority(c, now_utc), c.waiting_since, c.task_id))
    if config.kickstart and short_idle(short, observation):
        return _decide_kickstart(config, state, ranked, observation, short, daily, now_utc, day, never, out)
    if config.short_tail_minutes is not None and short is not None and short.state is WindowState.ACTIVE \
            and short.resets_at is not None:
        tail_start = short.resets_at - timedelta(minutes=config.short_tail_minutes)
        if now_utc < tail_start:
            return out(Action.WAIT, [Reason.BEFORE_SHORT_TAIL], [tail_start], config.idle_poll_s,
                       observation_id=observation.observation_id, never_fit_task_ids=never)

    # ---- steps 3-4: headroom, ranking, scan
    blocks: dict[str, tuple[Reason, ...]] = {}
    blocking_windows: list[str] = []
    daily_blocked = False
    for task in ranked:
        first: tuple[list[str], bool] | None = None
        for spec in task.slices:
            if _statically_impossible(config, spec):
                continue
            wins, dly = _slice_blockers(config, spec, observation.windows, daily)
            if not wins and not dly:
                return Decision(
                    action=Action.DISPATCH,
                    policy_revision=config.revision,
                    reasons=(Reason.DISPATCHABLE,),
                    next_check_at=now_utc + timedelta(seconds=config.active_monitor_interval_s),
                    observation_id=observation.observation_id,
                    task_id=task.task_id,
                    slice_name=spec.name,
                    estimates_bp=dict(spec.estimates_bp),
                    never_fit_task_ids=never,
                    local_day=day,
                    task_blocks=blocks,
                )
            if first is None:
                first = (wins, dly)
        assert first is not None  # a task has at least one slice
        wins, dly = first
        task_reasons: tuple[Reason, ...] = ()
        if wins:
            task_reasons += (Reason.INSUFFICIENT_WINDOW,)
            blocking_windows += [w for w in wins if w not in blocking_windows]
        if dly:
            task_reasons += (Reason.DAILY_CAP,)
            daily_blocked = True
        blocks[task.task_id] = task_reasons

    reasons = ([Reason.INSUFFICIENT_WINDOW] if blocking_windows else []) + ([Reason.DAILY_CAP] if daily_blocked else [])
    events = list(base_events)
    for w in blocking_windows:
        reset = observation.windows[w].resets_at
        if reset is not None:
            events.append(reset)
    if daily_blocked:
        events.append(next_local_day_start(config, now_utc, allowed_only=True))
    if blocking_windows:
        events.append(now_utc + timedelta(seconds=config.max_capacity_recheck_s))
    return out(Action.WAIT, reasons, events, config.max_capacity_recheck_s,
               observation_id=observation.observation_id,
               blocking_windows=tuple(sorted(blocking_windows)),
               task_blocks=blocks, never_fit_task_ids=never)


def _decide_kickstart(config, state, ranked, observation, short, daily, now_utc, day, never, out) -> Decision:
    """Idle short window inside the run period: dispatch exactly one kickstart, or nothing.

    Short headroom is not taken from the idle reading (it describes a window that has ended); the weekly
    reserve, the weekly headroom and the daily cap still apply.
    """
    weekly = observation.windows.get(config.weekly_window_key) if config.weekly_window_key else None
    period = weekly.epoch_id if weekly is not None else None
    kp = state.kickstart_period
    same_period = kp == period or (kp is not None and kp.same_as(period))
    attempts = state.kickstart_attempts if same_period else 0  # a new run period starts a fresh count
    if state.kickstart_fired:
        retry_at = None if state.kickstart_finished_at is None else \
            state.kickstart_finished_at + timedelta(seconds=config.kickstart_retry_after_s)
        if retry_at is None or now_utc < retry_at:  # one kickstart per idle stretch: wait for an ACTIVE window
            return out(Action.WAIT, [Reason.KICKSTART_PENDING], [retry_at] if retry_at else [],
                       config.max_capacity_recheck_s, observation_id=observation.observation_id,
                       never_fit_task_ids=never)
    if attempts >= config.kickstart_max_attempts:
        return out(Action.WAIT, [Reason.KICKSTART_EXHAUSTED], [], config.max_capacity_recheck_s,
                   observation_id=observation.observation_id, never_fit_task_ids=never)
    windows = {**observation.windows, SHORT_KEY: replace(short, used_percent=Decimal(0), used_bp=0)}
    best: tuple[tuple[int, int, int], TaskCandidate, SliceSpec] | None = None
    for rank, task in enumerate(ranked):
        for index, spec in enumerate(task.slices):
            est = spec.estimates_bp.get(SHORT_KEY)
            if est is None or est > config.kickstart_max_short_bp or _statically_impossible(config, spec):
                continue
            wins, dly = _slice_blockers(config, spec, windows, daily)
            if wins or dly:
                continue
            key = (est, rank, index)
            if best is None or key < best[0]:
                best = (key, task, spec)
    common = dict(policy_revision=config.revision, reasons=(Reason.KICKSTART,), kickstart=True, local_day=day,
                  next_check_at=now_utc + timedelta(seconds=config.active_monitor_interval_s),
                  observation_id=observation.observation_id, never_fit_task_ids=never)
    if best is not None:
        _, task, spec = best
        return Decision(Action.DISPATCH, task_id=task.task_id, slice_name=spec.name,
                        estimates_bp=dict(spec.estimates_bp), **common)
    if not ranked:  # nothing runnable: never spend a window on an empty queue
        return out(Action.WAIT, [Reason.EMPTY_QUEUE], [], config.idle_poll_s, never_fit_task_ids=never)
    spec = kickstart_slice(config)
    wins, dly = _slice_blockers(config, spec, windows, daily)
    if not wins and not dly:
        return Decision(Action.DISPATCH, slice_name=spec.name, estimates_bp=dict(spec.estimates_bp), **common)
    reasons = ([Reason.INSUFFICIENT_WINDOW] if wins else []) + ([Reason.DAILY_CAP] if dly else [])
    events = [observation.windows[w].resets_at for w in wins if observation.windows[w].resets_at is not None]
    if dly:
        events.append(next_local_day_start(config, now_utc, allowed_only=True))
    return out(Action.WAIT, reasons, events, config.max_capacity_recheck_s, observation_id=observation.observation_id,
               blocking_windows=tuple(sorted(wins)), never_fit_task_ids=never)


# ------------------------------------------------------------- revalidation


@dataclass(frozen=True)
class RevalidationResult:
    ok: bool
    reasons: tuple[Reason, ...] = ()
    blocking_windows: tuple[str, ...] = ()


def revalidate_claim(
    config: PolicyConfig,
    state: DurableState,
    slice_spec: SliceSpec,
    own_reservation_bp: int,
    observation: QuotaObservation,
    now_utc: datetime,
    now_mono: float,
    *,
    claim_day: date,
    claim_policy_revision: str,
    kickstart: bool = False,
) -> RevalidationResult:
    """Step 5 recheck of a claimed slice against a refreshed observation.

    `state.reserved_bp` includes the attempt's own reservation, which is excluded
    from the daily comparison. `state.outstanding_attempt_id` is expected to be
    the attempt itself and is not treated as a blocker. A `kickstart` claim accepts an idle
    short reading and does not take short headroom from it.
    """
    reasons: list[Reason] = []
    if claim_policy_revision != config.revision:
        reasons.append(Reason.POLICY_REVISION_CHANGED)
    if local_day(config, now_utc) != claim_day:
        reasons.append(Reason.DAY_CHANGED)
    reasons += _control_reasons(config, state, now_utc, own_attempt=True)
    check = check_observation(config, observation, now_utc, now_mono, allow_short_idle=kickstart)
    reasons += [r for r in check.reasons if r not in reasons]
    blocking: list[str] = []
    if check.action is None:
        for key in config.window_keys:
            est = slice_spec.estimates_bp.get(key)
            used = observation.windows[key].used_bp
            if kickstart and key == SHORT_KEY and short_idle(observation.windows[key], observation):
                used = 0
            headroom = FULL_BP - used - config.reserves_bp[key]
            if est is None or est > headroom:
                blocking.append(key)
        if blocking:
            reasons.append(Reason.INSUFFICIENT_WINDOW)
        daily = _daily_headroom(config, state, own_reservation_bp)
        if daily is not None and slice_spec.estimates_bp[_weekly_key(config)] > daily:
            reasons.append(Reason.DAILY_CAP)
    return RevalidationResult(not reasons, tuple(reasons), tuple(sorted(blocking)))
