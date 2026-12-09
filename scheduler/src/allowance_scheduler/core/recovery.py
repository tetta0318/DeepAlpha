"""Typed recovery reasons: why an attempt is outstanding or unsettled. The stored text format is unchanged.

Public: `RecoveryReason`, `recovery_text` (reason + optional detail -> the stored string), `is_unresolved`
(does a stored or reported reason string belong to an unresolved attempt). Depends on nothing in the package.
Public: RecoveryReason, recovery_text, is_unresolved. Imports only the stdlib.
"""

from __future__ import annotations

import enum


class RecoveryReason(str, enum.Enum):
    DISPATCH_UNKNOWN = "dispatch_unknown"  # stored as "dispatch_unknown: <detail>"
    TURN_NOT_FOUND = "turn_not_found_requires_reconcile"
    TURN_UNKNOWN = "turn_unknown_requires_reconcile"
    INTERRUPT_NEEDS_TURN_ID = "interrupt_needs_turn_id"
    INTERRUPT_UNCONFIRMED = "interrupt_unconfirmed"
    SCOPE_CHANGED = "scope_changed"
    BASELINE_MISSING = "baseline_missing"
    EPOCH_CHANGED = "epoch_changed"
    AMBIGUOUS_ZERO_DELTA = "ambiguous_zero_delta"
    AMBIGUOUS_REGRESSED = "ambiguous_regressed"
    UNSETTLED = "unsettled"  # stored as "unsettled:<verdict reason>" for a verdict that stayed undecided


def recovery_text(reason: RecoveryReason, detail: str = "") -> str:
    """The string stored in `attempt.recovery_reason` (format fixed since Phase 2)."""
    if reason is RecoveryReason.DISPATCH_UNKNOWN:
        return f"{reason.value}: {detail}".strip()
    if reason is RecoveryReason.UNSETTLED and detail:
        return f"{reason.value}:{detail}"
    return reason.value


# Families reported by earlier versions and by settlement verdicts that were not yet final.
_FAMILIES = ("turn_", "interrupt_", "ambiguous_", "epoch_", "zero_delta", "regressed", "stale_reading", "read_failed")
_STEMS = (*(r.value for r in RecoveryReason), *_FAMILIES)


def is_unresolved(text: str) -> bool:
    return text.startswith(_STEMS)
