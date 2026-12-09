"""Phase 1: pure quota admission, wake-up and active-turn monitoring policy.

Nothing here performs I/O, reads a clock, or draws randomness. The host passes
`now_utc` (persisted/calendar time) and `now_mono` (relative deadlines and
freshness) and, where jitter is needed, an `rng_value` in [0, 1).

Conventions
- Reason codes are machine-stable string enums; `blocking_windows` names the
  governing window keys that caused a capacity block.
- `Decision.next_check_at` is always set and strictly after `now_utc`. It is the
  earliest instant at which re-evaluation can change the outcome (or the retry
  point if a requested read does not happen). Queue/control changes are
  additional host-driven wake-ups.
"""

from __future__ import annotations

import enum
import math
from dataclasses import dataclass, field, replace
from datetime import date, datetime, time as dtime, timedelta, timezone
from decimal import Decimal
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .interfaces import (
    FULL_BP,
    QuotaFailureKind,
    QuotaObservation,
    QuotaReadFailure,
    WindowReading,
    WindowState,
    delta_bp_ceil,
    require_utc,
    same_epoch,
)

_UTC = timezone.utc
_MIN_GAP = timedelta(seconds=1)  # safety clamp: next check is always > now
SHORT_KEY = "short"  # the short governing window (tail and kickstart rules apply to it)
KICKSTART_KIND = "window-kickstart"  # built-in minimal workload (internal-only)
KICKSTART_PROJECT = "_scheduler"  # reserved project id of internally enqueued tasks
KICKSTART_SLICE_NAME = "kickstart"
_KICKSTART_ESTIMATES = {"short": 50, "weekly": 20}  # small fixed estimates (bp) of the built-in turn
_DAY_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}

# ------------------------------------------------------------------- config


def _day_number(value: int | str) -> int:
    if isinstance(value, bool):
        raise ValueError("invalid weekday")
    if isinstance(value, int):
        if 0 <= value <= 6:
            return value
        raise ValueError(f"weekday out of range: {value}")
    key = str(value).strip().lower()[:3]
    if key in _DAY_NAMES:
        return _DAY_NAMES[key]
    raise ValueError(f"unknown weekday: {value!r}")


def _positive_finite(name: str, value: float) -> None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number")


@dataclass(frozen=True)
class PolicyConfig:
    """Operator policy. Weekday numbers: Monday=0 ... Sunday=6 (names accepted)."""

    revision: str
    timezone: str
    allowed_days: frozenset  # normalized to ints in __post_init__
    reserves_bp: Mapping[str, int]  # one entry per governing window key
    daily_cap_bp: int | None = None  # None: no local daily cap
    weekly_window_key: str | None = None  # which window key the daily cap is measured on
    scope_id: str = "default"  # pinned quota scope
    mapping_revision: str = "1"  # pinned window mapping revision
    idle_rule_verified: bool = False  # probe-verified: IDLE window headroom is trustworthy
    snapshot_max_age_s: float = 15.0
    idle_poll_s: float = 5.0
    active_monitor_interval_s: float = 15.0
    max_capacity_recheck_s: float = 300.0
    backoff_base_s: float = 5.0
    backoff_cap_s: float = 300.0
    # time-window constraints (docs/01-quota-policy.md); the defaults leave every one of them off
    run_before_weekly_reset_hours: float | None = None  # dispatch only this close to the weekly reset
    short_tail_minutes: float | None = None  # dispatch only this close to the short window's reset
    short_reset_margin_s: float = 60.0  # turns are interrupted this long before the short reset
    kickstart: bool = False  # start an idle short window with one small turn
    kickstart_max_short_bp: int = 300
    kickstart_retry_after_s: float = 900.0  # re-kickstart this long after an attempt ended with the window still idle
    kickstart_max_attempts: int = 3  # consecutive kickstarts without an ACTIVE short window

    def __post_init__(self) -> None:
        object.__setattr__(self, "allowed_days", frozenset(_day_number(d) for d in self.allowed_days))
        object.__setattr__(self, "reserves_bp", dict(self.reserves_bp))
        self.validate()

    @property
    def window_keys(self) -> tuple[str, ...]:
        return tuple(sorted(self.reserves_bp))

    @property
    def loss_budget_s(self) -> float:
        """Active-turn tolerance without a valid observation: one monitor cycle plus the freshness budget."""
        return self.snapshot_max_age_s + self.active_monitor_interval_s

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def validate(self) -> None:
        if not self.revision:
            raise ValueError("revision must be non-empty")
        try:
            ZoneInfo(self.timezone)
        except (ZoneInfoNotFoundError, ValueError, TypeError, OSError) as exc:
            raise ValueError(f"invalid IANA timezone: {self.timezone!r}") from exc
        if not self.allowed_days:
            raise ValueError("allowed_days must be non-empty")
        if not self.reserves_bp:
            raise ValueError("reserves are required for every governing window")
        for key, reserve in self.reserves_bp.items():
            if not key:
                raise ValueError("window keys must be non-empty")
            if isinstance(reserve, bool) or not isinstance(reserve, int) or not 0 <= reserve <= FULL_BP:
                raise ValueError(f"reserve for {key!r} must be an int in [0, {FULL_BP}]")
        if self.daily_cap_bp is not None:
            cap = self.daily_cap_bp
            if isinstance(cap, bool) or not isinstance(cap, int) or not 0 < cap <= FULL_BP:
                raise ValueError(f"daily cap must be an int in (0, {FULL_BP}]")
            if self.weekly_window_key is None or self.weekly_window_key not in self.reserves_bp:
                raise ValueError("a daily cap requires a mapped weekly window with a reserve")
        elif self.weekly_window_key is not None and self.weekly_window_key not in self.reserves_bp:
            raise ValueError("weekly_window_key must be a governing window")
        for name in (
            "snapshot_max_age_s", "idle_poll_s", "active_monitor_interval_s",
            "max_capacity_recheck_s", "backoff_base_s", "backoff_cap_s",
        ):
            _positive_finite(name, getattr(self, name))
        if self.backoff_cap_s < self.backoff_base_s:
            raise ValueError("backoff cap must be >= base")
        if not self.scope_id or not self.mapping_revision:
            raise ValueError("scope_id and mapping_revision must be non-empty")
        hours = self.run_before_weekly_reset_hours
        if hours is not None:
            _positive_finite("run_before_weekly_reset_hours", hours)
            if self.weekly_window_key is None or self.weekly_window_key not in self.reserves_bp:
                raise ValueError("run_before_weekly_reset_hours requires a mapped weekly window")
        minutes = self.short_tail_minutes
        if minutes is not None:
            _positive_finite("short_tail_minutes", minutes)
            if not 1 <= minutes <= 300:
                raise ValueError("short_tail_minutes must be within [1, 300]")
        margin = self.short_reset_margin_s
        if isinstance(margin, bool) or not isinstance(margin, (int, float)) or not math.isfinite(margin) or margin < 0:
            raise ValueError("short_reset_margin_s must be a finite number >= 0")
        if not isinstance(self.kickstart, bool):
            raise ValueError("kickstart must be a boolean")
        kmax = self.kickstart_max_short_bp
        if isinstance(kmax, bool) or not isinstance(kmax, int) or kmax <= 0:
            raise ValueError("kickstart_max_short_bp must be a positive integer")
        retry = self.kickstart_retry_after_s
        if isinstance(retry, bool) or not isinstance(retry, (int, float)) or not math.isfinite(retry) or retry < 0:
            raise ValueError("kickstart_retry_after_s must be a finite number >= 0")
        attempts = self.kickstart_max_attempts
        if isinstance(attempts, bool) or not isinstance(attempts, int) or attempts <= 0:
            raise ValueError("kickstart_max_attempts must be a positive integer")
        if (self.kickstart or minutes is not None) and SHORT_KEY not in self.reserves_bp:
            raise ValueError("short_tail_minutes and kickstart require a governing 'short' window")


def deepalpha_profile(
    *, revision: str = "deepalpha-1", scope_id: str = "default", mapping_revision: str = "1"
) -> PolicyConfig:
    return PolicyConfig(
        revision=revision,
        timezone="Asia/Tokyo",
        allowed_days=frozenset(range(7)),
        reserves_bp={"short": 1000, "weekly": 1000},
        daily_cap_bp=None,
        weekly_window_key="weekly",
        scope_id=scope_id,
        mapping_revision=mapping_revision,
        run_before_weekly_reset_hours=72,
        short_tail_minutes=60,
        short_reset_margin_s=60,
        kickstart=True,
        kickstart_max_short_bp=300,
        kickstart_retry_after_s=900,
        kickstart_max_attempts=3,
    )


def all_days_profile(
    timezone: str,
    reserves: Mapping[str, int],
    *,
    revision: str = "all-days-1",
    scope_id: str = "default",
    mapping_revision: str = "1",
    weekly_window_key: str | None = None,
) -> PolicyConfig:
    return PolicyConfig(
        revision=revision,
        timezone=timezone,
        allowed_days=frozenset(range(7)),
        reserves_bp=dict(reserves),
        daily_cap_bp=None,
        weekly_window_key=weekly_window_key,
        scope_id=scope_id,
        mapping_revision=mapping_revision,
    )


# --------------------------------------------------------------- input types


@dataclass(frozen=True)
class SliceSpec:
    name: str
    estimates_bp: Mapping[str, int]  # positive int per governing window key

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("slice name must be non-empty")
        if not self.estimates_bp:
            raise ValueError("slice needs estimates")
        for key, est in self.estimates_bp.items():
            if isinstance(est, bool) or not isinstance(est, int) or est <= 0:
                raise ValueError(f"estimate for {key!r} must be a positive integer")
        object.__setattr__(self, "estimates_bp", dict(self.estimates_bp))


@dataclass(frozen=True)
class TaskCandidate:
    task_id: str
    base_priority: int  # 0..99
    waiting_since: datetime  # when the task last became runnable (ranking tie-break)
    slices: Sequence[SliceSpec]  # preferred order, non-empty
    eligible_wait_s: float = 0.0  # accumulated eligible wait, frozen as of `eligible_since` (or now)
    eligible_since: datetime | None = None  # start of the currently running eligible stretch
    dependencies_satisfied: bool = True
    retry_at: datetime | None = None
    expires_at: datetime | None = None

    def __post_init__(self) -> None:
        if isinstance(self.base_priority, bool) or not isinstance(self.base_priority, int) or not 0 <= self.base_priority <= 99:
            raise ValueError("base_priority must be an int in [0, 99]")
        if not self.slices:
            raise ValueError("a task needs at least one slice")
        names = [s.name for s in self.slices]
        if len(set(names)) != len(names):
            raise ValueError("slice names must be distinct")
        if not math.isfinite(self.eligible_wait_s) or self.eligible_wait_s < 0:
            raise ValueError("eligible_wait_s must be finite and non-negative")
        object.__setattr__(self, "slices", tuple(self.slices))
        for v in (self.waiting_since, self.eligible_since, self.retry_at, self.expires_at):
            if v is not None:
                require_utc(v)


@dataclass(frozen=True)
class DurableState:
    stopped: bool = False
    paused: bool = False
    outstanding_attempt_id: str | None = None
    scope_verified: bool = True
    provider_retry_until: datetime | None = None
    charged_bp: int = 0  # settled weekly charge for the claim day
    reserved_bp: int = 0  # unsettled reservations for the claim day (includes an attempt's own)
    ledger_day: date | None = None  # local day the ledger totals belong to, when known
    consecutive_read_failures: int = 0  # drives backoff for failures / unchanged due resets
    kickstart_fired: bool = False  # a kickstart was sent and no ACTIVE short window has been observed since
    kickstart_attempts: int = 0  # consecutive kickstarts without an observed ACTIVE short window
    kickstart_finished_at: datetime | None = None  # when the last kickstart attempt resolved (None: not yet)
    kickstart_period: str | None = None  # weekly epoch id the attempt count belongs to (a new epoch resets it)

    def __post_init__(self) -> None:
        if self.provider_retry_until is not None:
            require_utc(self.provider_retry_until)
        if self.charged_bp < 0 or self.reserved_bp < 0 or self.consecutive_read_failures < 0:
            raise ValueError("ledger values and failure counts must be non-negative")


# ------------------------------------------------------------------ outputs


class Action(str, enum.Enum):
    DISPATCH = "dispatch"
    WAIT = "wait"
    READ_QUOTA = "read_quota"
    REFRESH_QUOTA = "refresh_quota"
    REFUSE = "refuse"


class Reason(str, enum.Enum):
    EMPTY_QUEUE = "empty_queue"
    DEPENDENCIES_OR_RETRY = "dependencies_or_retry"
    TASK_EXPIRED = "task_expired"
    PAUSED = "paused"
    STOPPED = "stopped"
    DISALLOWED_DAY = "disallowed_day"
    ATTEMPT_OUTSTANDING = "attempt_outstanding"
    SCOPE_UNVERIFIED = "scope_unverified"
    PROVIDER_RETRY_DEADLINE = "provider_retry_deadline"
    LEDGER_DAY_MISMATCH = "ledger_day_mismatch"
    NO_OBSERVATION = "no_observation"
    QUOTA_READ_FAILED = "quota_read_failed"
    STALE_OBSERVATION = "stale_observation"
    MISSING_WINDOW = "missing_window"
    MAPPING_MISMATCH = "mapping_mismatch"
    INVALID_OBSERVATION = "invalid_observation"
    RESET_DUE = "reset_due"
    IDLE_UNVERIFIED = "idle_unverified"
    INSUFFICIENT_WINDOW = "insufficient_window"  # per-window detail in blocking_windows
    DAILY_CAP = "daily_cap"
    NEVER_FITS = "never_fits"
    DISPATCHABLE = "dispatchable"
    POLICY_REVISION_CHANGED = "policy_revision_changed"
    DAY_CHANGED = "day_changed"
    OUTSIDE_RUN_PERIOD = "outside_run_period"
    BEFORE_SHORT_TAIL = "before_short_tail"
    KICKSTART = "kickstart"  # decision reason when the dispatch is a window kickstart
    KICKSTART_PENDING = "kickstart_pending"  # a kickstart was sent; waiting for the short window to turn ACTIVE
    KICKSTART_EXHAUSTED = "kickstart_exhausted"  # kickstart_max_attempts reached without an ACTIVE short window


@dataclass(frozen=True)
class Decision:
    action: Action
    policy_revision: str
    reasons: tuple[Reason, ...]
    next_check_at: datetime
    observation_id: str | None = None
    task_id: str | None = None
    slice_name: str | None = None
    estimates_bp: Mapping[str, int] | None = None
    blocking_windows: tuple[str, ...] = ()
    task_blocks: Mapping[str, tuple[Reason, ...]] = field(default_factory=dict)
    never_fit_task_ids: tuple[str, ...] = ()
    local_day: date | None = None
    kickstart: bool = False  # the dispatch starts an idle short window; task_id None = the built-in turn


# ---------------------------------------------------------------- calendar


def local_day(config: PolicyConfig, instant: datetime) -> date:
    return require_utc(instant).astimezone(config.tz).date()


def _day_start_utc(config: PolicyConfig, day: date) -> datetime:
    return datetime.combine(day, dtime(0, 0), tzinfo=config.tz).astimezone(_UTC)


def next_local_day_start(config: PolicyConfig, now_utc: datetime, *, allowed_only: bool) -> datetime:
    """First civil midnight after `now_utc` (of an allowed day when `allowed_only`)."""
    day = local_day(config, now_utc)
    for _ in range(8):
        day += timedelta(days=1)
        if not allowed_only or day.weekday() in config.allowed_days:
            return _day_start_utc(config, day)
    raise AssertionError("unreachable: allowed_days is non-empty")  # pragma: no cover


def day_allowed(config: PolicyConfig, now_utc: datetime) -> bool:
    return local_day(config, now_utc).weekday() in config.allowed_days


# ----------------------------------------------------------------- backoff


def backoff_delay(failures: int, rng_value: float, *, base_s: float = 5.0, cap_s: float = 300.0) -> float:
    """Bounded exponential backoff with jitter: base*2^failures*(1 + rng/2), capped.

    `rng_value` in [0, 1) is injected. The result lies within [base, cap].
    """
    if failures < 0:
        raise ValueError("failures must be >= 0")
    if not (0.0 <= rng_value < 1.0):
        raise ValueError("rng_value must be in [0, 1)")
    raw = min(cap_s, base_s * (2 ** min(failures, 60)))
    return min(cap_s, raw * (1.0 + 0.5 * rng_value))


# ------------------------------------------------------------- observations

_ACTION_ORDER = [Action.REFUSE, Action.WAIT, Action.READ_QUOTA, Action.REFRESH_QUOTA]


@dataclass(frozen=True)
class _ObsCheck:
    reasons: tuple[Reason, ...]
    action: Action | None  # None: usable for admission


def short_idle(reading: WindowReading | None, obs: QuotaObservation) -> bool:
    """Initial idle rule (docs/01-quota-policy.md): the short reset precedes the observation's receive time.

    A reading the provider already reports as IDLE counts too. Not probe-verified, so it is used only for
    the kickstart decision (never for headroom) and to skip monitoring of an expired short reading.
    """
    if reading is None:
        return False
    if reading.state is WindowState.IDLE:
        return True
    return reading.resets_at is not None and reading.resets_at < obs.received_at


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


def _check_observation(config: PolicyConfig, obs: QuotaObservation, now_utc: datetime, now_mono: float, *,
                       allow_short_idle: bool = False) -> _ObsCheck:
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

    if obs.scope_id != config.scope_id or obs.mapping_revision != config.mapping_revision:
        add(Reason.MAPPING_MISMATCH, Action.REFUSE)
    for key in config.window_keys:
        reading = obs.windows.get(key)
        if reading is None:
            add(Reason.MISSING_WINDOW, Action.WAIT)
        elif not 0 <= reading.used_bp <= FULL_BP or not reading.used_percent.is_finite():
            add(Reason.INVALID_OBSERVATION, Action.WAIT)
        elif reading.state is WindowState.ACTIVE and reading.resets_at is None:
            add(Reason.INVALID_OBSERVATION, Action.WAIT)
    age_req = now_mono - obs.requested_mono
    age_rcv = now_mono - obs.received_mono
    if age_rcv < 0 or age_req < 0:
        add(Reason.INVALID_OBSERVATION, Action.WAIT)
    elif age_req > config.snapshot_max_age_s or age_rcv > config.snapshot_max_age_s:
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
    return _ObsCheck(tuple(reasons), action)


# ----------------------------------------------------------------- headroom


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
    if config.daily_cap_bp is not None and spec.estimates_bp[config.weekly_window_key] > config.daily_cap_bp:
        return True
    return False


def _slice_blockers(
    config: PolicyConfig, spec: SliceSpec, windows: Mapping[str, WindowReading], daily_headroom: int | None
) -> tuple[list[str], bool]:
    short = [
        key for key in config.window_keys
        if spec.estimates_bp[key] > FULL_BP - windows[key].used_bp - config.reserves_bp[key]
    ]
    daily = daily_headroom is not None and spec.estimates_bp[config.weekly_window_key] > daily_headroom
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
    check = _check_observation(config, observation, now_utc, now_mono, allow_short_idle=config.kickstart)
    if check.action is not None:
        fallback = config.idle_poll_s if check.action is Action.READ_QUOTA else backoff_s
        return out(check.action, check.reasons, [], fallback,
                   observation_id=observation.observation_id, never_fit_task_ids=never)

    # ---- time-window constraints: run period (weekly tail), then short-window tail / kickstart
    if config.run_before_weekly_reset_hours is not None:
        weekly = observation.windows[config.weekly_window_key]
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
        if observation.windows[w].resets_at is not None:
            events.append(observation.windows[w].resets_at)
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
    same_period = state.kickstart_period == period or same_epoch(state.kickstart_period, period)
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
    check = _check_observation(config, observation, now_utc, now_mono, allow_short_idle=kickstart)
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
        if daily is not None and slice_spec.estimates_bp[config.weekly_window_key] > daily:
            reasons.append(Reason.DAILY_CAP)
    return RevalidationResult(not reasons, tuple(reasons), tuple(sorted(blocking)))


# ------------------------------------------------------------------ monitor


class MonitorAction(str, enum.Enum):
    CONTINUE = "continue"
    REQUEST_INTERRUPT = "request_interrupt"
    AWAIT_OUTCOME = "await_outcome"  # interrupt already requested; wait for terminal evidence


class MonitorReason(str, enum.Enum):
    OK = "ok"
    RESERVE_REACHED = "reserve_reached"
    QUOTA_EXHAUSTED = "quota_exhausted"
    DAILY_CAP_REACHED = "daily_cap_reached"
    OBSERVATION_LOST = "observation_lost"
    DEADLINE = "deadline"
    STOP_REQUESTED = "stop_requested"
    RESET_ATTRIBUTION_LOST = "reset_attribution_lost"
    INTERRUPT_PENDING = "interrupt_pending"


@dataclass(frozen=True)
class MonitorDecision:
    action: MonitorAction
    reasons: tuple[MonitorReason, ...]
    next_check_mono: float
    attempt_outstanding: bool = True  # monitoring never resolves an attempt
    read_needed: bool = False  # a fresh observation should be requested


def monitor(
    config: PolicyConfig,
    *,
    baseline: QuotaObservation,
    latest: QuotaObservation | QuotaReadFailure | None,
    prior_day_charged_bp: int,
    last_valid_mono: float,
    now_mono: float,
    deadline_mono: float,
    stop_requested: bool,
    interrupt_already_requested: bool,
    other_reserved_bp: int = 0,
) -> MonitorDecision:
    """Evaluate an active turn (P1.5). Requests interruption at most once.

    `last_valid_mono` is the receive time of the last valid observation (the
    baseline counts). A window is "reached" when used_bp >= 10000 - reserve; the
    daily cap is reached when prior charges + attributable weekly delta >= cap.
    The result never resolves the attempt (`attempt_outstanding` stays True).
    """
    tick = now_mono + config.active_monitor_interval_s
    reasons: list[MonitorReason] = []

    if stop_requested:
        reasons.append(MonitorReason.STOP_REQUESTED)
    if now_mono >= deadline_mono:
        reasons.append(MonitorReason.DEADLINE)

    valid = isinstance(latest, QuotaObservation) and _monitor_obs_valid(config, latest, baseline, now_mono)
    if isinstance(latest, QuotaReadFailure) and latest.kind is QuotaFailureKind.INSUFFICIENT_ALLOWANCE:
        reasons.append(MonitorReason.QUOTA_EXHAUSTED)
    if valid:
        reasons += _monitor_limits(config, baseline, latest, prior_day_charged_bp + other_reserved_bp)
    elif now_mono - last_valid_mono > config.loss_budget_s:
        reasons.append(MonitorReason.OBSERVATION_LOST)

    if interrupt_already_requested:
        return MonitorDecision(MonitorAction.AWAIT_OUTCOME, (MonitorReason.INTERRUPT_PENDING,), tick)
    if reasons:
        return MonitorDecision(MonitorAction.REQUEST_INTERRUPT, tuple(dict.fromkeys(reasons)), tick)
    nxt = min(tick, deadline_mono, last_valid_mono + config.loss_budget_s)
    if nxt <= now_mono:
        nxt = now_mono + 0.001
    return MonitorDecision(MonitorAction.CONTINUE, (MonitorReason.OK,), nxt, read_needed=not valid)


def _monitor_obs_valid(config: PolicyConfig, obs: QuotaObservation, baseline: QuotaObservation, now_mono: float) -> bool:
    """Complete, pinned, fresh, and (with a weekly window) with a known epoch on both sides."""
    if obs.scope_id != config.scope_id or obs.mapping_revision != config.mapping_revision:
        return False
    for key in config.window_keys:
        r = obs.windows.get(key)
        if r is None or not 0 <= r.used_bp <= FULL_BP:
            return False
    if now_mono - obs.received_mono > config.snapshot_max_age_s or now_mono - obs.requested_mono > config.snapshot_max_age_s:
        return False
    wk = config.weekly_window_key
    if wk is not None:
        b = baseline.windows.get(wk)
        if obs.windows[wk].epoch_id is None or b is None or b.epoch_id is None:
            return False
    return True


def _monitor_limits(config: PolicyConfig, baseline: QuotaObservation, latest: QuotaObservation, prior_bp: int) -> list[MonitorReason]:
    reasons: list[MonitorReason] = []
    for key in config.window_keys:
        if config.kickstart and key == SHORT_KEY and short_idle(latest.windows[key], latest):
            continue  # an expired short reading says nothing about the window a kickstart is starting
        used = latest.windows[key].used_bp
        if used >= FULL_BP:
            reasons.append(MonitorReason.QUOTA_EXHAUSTED)
        elif used >= FULL_BP - config.reserves_bp[key]:
            reasons.append(MonitorReason.RESERVE_REACHED)
    wk = config.weekly_window_key
    if wk is not None:
        b, cur = baseline.windows[wk], latest.windows[wk]
        if not same_epoch(b.epoch_id, cur.epoch_id):
            reasons.append(MonitorReason.RESET_ATTRIBUTION_LOST)
        elif config.daily_cap_bp is not None:
            delta = max(0, delta_bp_ceil(b.used_percent, cur.used_percent))
            if prior_bp + delta >= config.daily_cap_bp:
                reasons.append(MonitorReason.DAILY_CAP_REACHED)
    return reasons


# Public alias used by the worker's monitor loop.
monitor_observation_valid = _monitor_obs_valid
