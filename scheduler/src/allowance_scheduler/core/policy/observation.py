"""Observation checks shared by admission and monitoring.
Public: inspect_observation, short_idle. Imports only core, interfaces and epoch.
"""

from __future__ import annotations

from dataclasses import dataclass

from ...interfaces import FULL_BP, QuotaObservation, WindowReading, WindowState
from .config import PolicyConfig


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


@dataclass(frozen=True)
class ObservationFindings:
    """Structural problems of one observation, shared by admission (all of them matter) and monitoring.

    `window_problems` lists, per governing window in key order, the first problem found for it:
    "missing" (no reading) or "invalid" (bad value, or an ACTIVE reading without a reset instant).
    Monitoring only looks at `mapping_mismatch`, `out_of_range` and `stale`.
    """

    mapping_mismatch: bool
    window_problems: tuple[tuple[str, str], ...]
    out_of_range: bool  # a governing reading is missing or has used_bp outside [0, FULL_BP]
    clock_skew: bool  # a request/receive instant lies in the future of `now_mono`
    stale: bool  # older than snapshot_max_age_s

    @property
    def missing_window(self) -> bool:
        return any(kind == "missing" for _, kind in self.window_problems)


def inspect_observation(config: PolicyConfig, obs: QuotaObservation, now_mono: float) -> ObservationFindings:
    """The one structural validation of an observation against the pinned scope, window set and freshness."""
    problems: list[tuple[str, str]] = []
    out_of_range = False
    for key in config.window_keys:
        reading = obs.windows.get(key)
        if reading is None:
            problems.append((key, "missing"))
            out_of_range = True
        elif not 0 <= reading.used_bp <= FULL_BP:
            problems.append((key, "invalid"))
            out_of_range = True
        elif not reading.used_percent.is_finite():
            problems.append((key, "invalid"))
        elif reading.state is WindowState.ACTIVE and reading.resets_at is None:
            problems.append((key, "invalid"))
    age_req = now_mono - obs.requested_mono
    age_rcv = now_mono - obs.received_mono
    return ObservationFindings(
        mapping_mismatch=obs.scope_id != config.scope_id or obs.mapping_revision != config.mapping_revision,
        window_problems=tuple(problems),
        out_of_range=out_of_range,
        clock_skew=age_rcv < 0 or age_req < 0,
        stale=age_req > config.snapshot_max_age_s or age_rcv > config.snapshot_max_age_s,
    )

