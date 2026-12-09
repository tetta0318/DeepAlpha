"""Calendar rules: local civil days, allowed weekdays, day boundaries and retry backoff.
Public: local_day, next_local_day_start, day_allowed, backoff_delay. Imports only core, interfaces and epoch.
"""

from __future__ import annotations

from datetime import date, datetime, time as dtime, timedelta, timezone

from ...interfaces import require_utc
from .config import PolicyConfig

_UTC = timezone.utc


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
