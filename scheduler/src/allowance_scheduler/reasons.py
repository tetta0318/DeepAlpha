"""Phase 4: machine-stable reason codes and the categories operators and scripts branch on.

Reason codes are the strings produced by the policy (`policy.Reason`), the live gate
(`contract` and `codex_executor` codes) and the CLI itself. Categories group them:

| category | meaning |
| --- | --- |
| empty_queue | nothing is queued |
| dependencies_or_retry | queued work waits for prerequisites or a retry time |
| paused / stopped | operator admission control |
| disallowed_day | the local calendar day is not allowed |
| insufficient_quota_window | every candidate slice is too large for a window's headroom |
| daily_cap | the scheduler daily cap blocks every candidate slice |
| invalid_readings | stale, missing, invalid, failed or unverifiable quota observations |
| unverified_setup | contract / included-only / identity prerequisites are not satisfied |
| unresolved_attempt | an attempt is outstanding and needs time or `reconcile` |
| never_fits | a slice can never fit the configured reserves/cap |
"""

from __future__ import annotations

from typing import Iterable

CATEGORIES = {
    "empty_queue": "empty_queue",
    "dependencies_or_retry": "dependencies_or_retry",
    "task_expired": "dependencies_or_retry",
    "paused": "paused",
    "stopped": "stopped",
    "disallowed_day": "disallowed_day",
    "insufficient_window": "insufficient_quota_window",
    "daily_cap": "daily_cap",
    "never_fits": "never_fits",
    "attempt_outstanding": "unresolved_attempt",
    "dispatchable": "dispatchable",
    "provider_retry_deadline": "provider_retry",
    # readings
    "no_observation": "invalid_readings",
    "quota_read_failed": "invalid_readings",
    "stale_observation": "invalid_readings",
    "missing_window": "invalid_readings",
    "invalid_observation": "invalid_readings",
    "reset_due": "invalid_readings",
    "idle_unverified": "invalid_readings",
    "observation_unavailable": "invalid_readings",
    "observation_stale": "invalid_readings",
    "ordinary_usage_unknown": "invalid_readings",
    # setup
    "mapping_mismatch": "unverified_setup",
    "scope_unverified": "unverified_setup",
    "binary_unverified": "unverified_setup",
    "binary_version_mismatch": "unverified_setup",
    "schema_unverified": "unverified_setup",
    "schema_digest_drift": "unverified_setup",
    "mapping_unverified": "unverified_setup",
    "mapping_revision_mismatch": "unverified_setup",
    "profile_unverified": "unverified_setup",
    "included_only_unverified": "unverified_setup",
    "supervised_turn_unverified": "unverified_setup",
    "identity_not_ok": "unverified_setup",
    "identity_unreadable": "unverified_setup",
    "ordinary_usage_not_allowed": "unverified_setup",
    "contract_status_invalid": "unverified_setup",
    # policy state
    "ledger_day_mismatch": "policy_state",
    "policy_revision_changed": "policy_state",
    "day_changed": "policy_state",
}

READING_REASONS = frozenset(r for r, c in CATEGORIES.items() if c == "invalid_readings")
RESERVE_CROSSING_REASONS = frozenset({"reserve_reached", "quota_exhausted", "daily_cap_reached"})


_UNRESOLVED_PREFIXES = ("turn_", "interrupt_", "dispatch_unknown", "ambiguous_", "unsettled", "epoch_", "scope_changed",
                        "baseline_missing", "read_failed", "zero_delta", "regressed", "stale_reading")


def category(reason: str) -> str:
    known = CATEGORIES.get(reason)
    if known is not None:
        return known
    return "unresolved_attempt" if reason.startswith(_UNRESOLVED_PREFIXES) else "other"


def categories(reasons: Iterable[str]) -> list[str]:
    out: list[str] = []
    for r in reasons:
        c = category(r)
        if c not in out:
            out.append(c)
    return out
