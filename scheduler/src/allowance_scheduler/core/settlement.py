"""Phase 2: pure meter-settlement evaluation (see docs/02-durable-queue.md, "Meter settlement").
Public: evaluate, finalize_at_deadline, SettlementConfig. Imports only core, interfaces and epoch.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping

from ..interfaces import QuotaFailureKind, QuotaObservation, QuotaReadResult, delta_bp_ceil
from ..epoch import to_storage
from .recovery import RecoveryReason, recovery_text
from .policy import PolicyConfig


@dataclass(frozen=True)
class SettlementConfig:
    deadline_s: float = 60.0  # poll window after the terminal observation
    poll_interval_s: float = 5.0
    # Only set when the live contract supplies affirmative evidence that a zero weekly delta
    # after a possibly dispatched turn means "no usage". Default is the strict behaviour.
    zero_delta_is_settlement: bool = False
    # Decided 2026-12-10 from the supervised run: provider usage is integer percent, so a
    # small turn can leave the weekly reading unchanged. When the weekly delta is zero but
    # another mapped window rose within the same epoch, the meter has demonstrably reflected
    # the turn and the hidden weekly delta is below one reporting step. Charge this bound
    # (one step, 100 bp) instead of leaving the attempt ambiguous. None restores strict mode.
    zero_delta_precision_bound_bp: int | None = 100
    # None: always poll to the deadline. N: settle early after N consecutive identical positive readings.
    early_settle_stable_reads: int | None = None

    def __post_init__(self) -> None:
        if not self.deadline_s >= 0 or not self.poll_interval_s > 0:
            raise ValueError("deadline must be >= 0 and poll interval > 0")
        bound = self.zero_delta_precision_bound_bp
        if bound is not None and (isinstance(bound, bool) or not isinstance(bound, int) or bound <= 0):
            raise ValueError("zero_delta_precision_bound_bp must be a positive int or None")
        if self.early_settle_stable_reads is not None and self.early_settle_stable_reads < 1:
            raise ValueError("early_settle_stable_reads must be >= 1")


@dataclass(frozen=True)
class Verdict:
    kind: str  # charge | unavailable | wait | unsettled
    charged_bp: int = 0
    reason: str = ""
    evidence: Mapping[str, Any] = field(default_factory=dict)


_FINAL_FAILURES = {QuotaFailureKind.IDENTITY_CHANGED, QuotaFailureKind.MAPPING_MISMATCH}


def evaluate(config: PolicyConfig, cfg: SettlementConfig, baseline: QuotaObservation | None,
             result: QuotaReadResult, terminal_at: datetime) -> Verdict:
    """Judge one post-turn reading against the pre-dispatch baseline."""
    wk = config.weekly_window_key
    base_ev: dict[str, Any] = {
        "baseline_observation_id": baseline.observation_id if baseline else None,
        # Whole-account deltas can include manual usage: never auto-reduce estimates from them.
        "suitable_for_estimate_reduction": False,
    }
    if wk is None:
        return Verdict("unavailable", 0, "no_weekly_window", {
            **base_ev, "post_observation_id": getattr(result, "observation_id", None),
            "note": "no weekly window and no daily cap: charge unavailable"})
    if not hasattr(result, "windows"):
        if result.kind in _FINAL_FAILURES:  # type: ignore[union-attr]
            return Verdict("unsettled", 0, RecoveryReason.SCOPE_CHANGED.value, {**base_ev, "failure": result.kind.value})  # type: ignore[union-attr]
        return Verdict("wait", 0, f"read_failed:{result.kind.value}", base_ev)  # type: ignore[union-attr]
    obs: QuotaObservation = result  # type: ignore[assignment]
    base_ev["post_observation_id"] = obs.observation_id
    if obs.scope_id != config.scope_id or obs.mapping_revision != config.mapping_revision:
        return Verdict("unsettled", 0, RecoveryReason.SCOPE_CHANGED.value, base_ev)
    if baseline is None or wk not in baseline.windows:
        return Verdict("unsettled", 0, RecoveryReason.BASELINE_MISSING.value, base_ev)
    if obs.requested_at < terminal_at:
        return Verdict("wait", 0, "stale_reading", base_ev)
    b, p = baseline.windows[wk], obs.windows.get(wk)
    if p is None:
        return Verdict("wait", 0, "missing_window", base_ev)
    if b.epoch_id is None or p.epoch_id is None:
        return Verdict("wait", 0, "epoch_unknown", base_ev)
    if not b.epoch_id.same_as(p.epoch_id):
        return Verdict("unsettled", 0, RecoveryReason.EPOCH_CHANGED.value,
                       {**base_ev, "baseline_epoch": to_storage(b.epoch_id), "post_epoch": to_storage(p.epoch_id)})
    delta = delta_bp_ceil(b.used_percent, p.used_percent)
    ev = {**base_ev, "before_percent": str(b.used_percent), "after_percent": str(p.used_percent), "delta_bp": delta}
    if delta > 0:
        return Verdict("charge", delta, "same_epoch_delta", ev)
    if delta == 0:
        if cfg.zero_delta_is_settlement:
            return Verdict("charge", 0, "zero_delta_affirmative", ev)
        moved = _reflected_windows(baseline, obs, wk)
        if cfg.zero_delta_precision_bound_bp is not None and moved:
            return Verdict("charge", cfg.zero_delta_precision_bound_bp, "zero_delta_precision_bound",
                           {**ev, "reflected_windows": moved})
        return Verdict("wait", 0, "zero_delta", ev)
    return Verdict("wait", 0, "regressed", ev)


def _reflected_windows(baseline: QuotaObservation, obs: QuotaObservation, weekly_key: str) -> list[str]:
    """Other mapped windows that rose within the same epoch: evidence the meter reflected the turn."""
    moved = []
    for key, before in baseline.windows.items():
        after = obs.windows.get(key)
        if key == weekly_key or after is None or before.epoch_id is None or not before.epoch_id.same_as(after.epoch_id):
            continue
        if delta_bp_ceil(before.used_percent, after.used_percent) > 0:
            moved.append(key)
    return sorted(moved)


_FINAL_REASON = {"zero_delta": RecoveryReason.AMBIGUOUS_ZERO_DELTA, "regressed": RecoveryReason.AMBIGUOUS_REGRESSED}


def finalize_at_deadline(v: Verdict) -> Verdict:
    """A still-waiting verdict at the settlement deadline leaves the attempt unsettled."""
    if v.kind != "wait":
        return v
    final = _FINAL_REASON.get(v.reason)
    reason = recovery_text(final) if final is not None else recovery_text(RecoveryReason.UNSETTLED, v.reason)
    return Verdict("unsettled", 0, reason, v.evidence)
