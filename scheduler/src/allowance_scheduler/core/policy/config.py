"""Policy configuration: operator policy, its validation and the built-in profiles.
Public: PolicyConfig, deepalpha_profile, all_days_profile. Imports only core, interfaces and epoch.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Mapping
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ...interfaces import FULL_BP

SHORT_KEY = "short"  # the short governing window (tail and kickstart rules apply to it)
KICKSTART_KIND = "window-kickstart"  # built-in minimal workload (internal-only)
KICKSTART_PROJECT = "_scheduler"  # reserved project id of internally enqueued tasks
KICKSTART_SLICE_NAME = "kickstart"
_DAY_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_DAY_NAMES = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}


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
