"""Active-turn monitoring (P1.5): decides whether a running turn continues or must be interrupted.
Public: monitor, monitor_observation_valid. Imports only core, interfaces and epoch.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass

from ...interfaces import (
    FULL_BP,
    QuotaFailureKind,
    QuotaObservation,
    QuotaReadFailure,
    delta_bp_ceil,
)
from .config import SHORT_KEY, PolicyConfig
from .observation import inspect_observation, short_idle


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

    valid = isinstance(latest, QuotaObservation) and monitor_observation_valid(config, latest, baseline, now_mono)
    if isinstance(latest, QuotaReadFailure) and latest.kind is QuotaFailureKind.INSUFFICIENT_ALLOWANCE:
        reasons.append(MonitorReason.QUOTA_EXHAUSTED)
    if valid and isinstance(latest, QuotaObservation):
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


def monitor_observation_valid(config: PolicyConfig, obs: QuotaObservation, baseline: QuotaObservation,
                              now_mono: float) -> bool:
    """Complete, pinned, fresh, and (with a weekly window) with a known epoch on both sides."""
    found = inspect_observation(config, obs, now_mono)
    if found.mapping_mismatch or found.out_of_range or found.stale:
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
        if b.epoch_id is None or not b.epoch_id.same_as(cur.epoch_id):
            reasons.append(MonitorReason.RESET_ATTRIBUTION_LOST)
        elif config.daily_cap_bp is not None:
            delta = max(0, delta_bp_ceil(b.used_percent, cur.used_percent))
            if prior_bp + delta >= config.daily_cap_bp:
                reasons.append(MonitorReason.DAILY_CAP_REACHED)
    return reasons
