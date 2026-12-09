"""Phase 4: utilization metrics computed from the store (read-only).

Everything here is derived from persisted rows: tasks and transitions, attempts, the ledger, the
decision history (with its per-decision detail) and observations. Durations are attributed from the
decision history. A decision covers the span until the next decision, capped at the decision's own
`next_check_at`; time when no process was running is therefore not attributed to any reason.

Provider and ledger accuracy limits are tracked separately: `blocked_by_readings` is time blocked
by stale, missing, invalid or failed quota readings and is reported apart from
`blocked_by_quota` (readings were valid and the work did not fit).
Public: compute_metrics. May import core and interfaces.
"""

from __future__ import annotations

import json
from collections import Counter
from datetime import datetime
from typing import Any

from ..core.policy import PolicyConfig
from ..interfaces import FULL_BP
from .reasons import READING_REASONS, RESERVE_CROSSING_REASONS, category
from ..core.store import Rec, Store, loads, parse_dt


def _secs(a: datetime | None, b: datetime | None) -> float:
    if a is None or b is None:
        return 0.0
    return max(0.0, (b - a).total_seconds())


def _load(row: Rec) -> dict[str, Any]:
    return {**row, "reasons": loads(row.reasons_json, []), "detail": loads(row.get("detail_json"), {}) or {},
            "at_dt": parse_dt(row.at), "next_dt": parse_dt(row.next_check_at)}


def decision_spans(decisions: list[dict[str, Any]], now: datetime) -> list[tuple[dict[str, Any], float]]:
    """Seconds attributed to each decision (see the module docstring)."""
    spans = []
    for i, d in enumerate(decisions):
        end = decisions[i + 1]["at_dt"] if i + 1 < len(decisions) else now
        if d["next_dt"] is not None and d["next_dt"] < end:
            end = d["next_dt"]
        spans.append((d, _secs(d["at_dt"], end)))
    return spans


def latest_observation(store: Store) -> dict[str, Any] | None:
    row = store.one("SELECT * FROM observation ORDER BY received_at DESC, rowid DESC LIMIT 1")
    if row is None:
        return None
    payload = json.loads(row.payload_json)
    return {"kind": row.kind, "received_at": row.received_at, "payload": payload, "id": row.observation_id}


def latest_valid_observation(store: Store) -> dict[str, Any] | None:
    row = store.one("SELECT * FROM observation WHERE kind='observation' ORDER BY received_at DESC, rowid DESC LIMIT 1")
    if row is None:
        return None
    return {"kind": row.kind, "received_at": row.received_at, "payload": json.loads(row.payload_json), "id": row.observation_id}


def allowance_left(obs: dict[str, Any] | None, policy: PolicyConfig | None, now: datetime) -> dict[str, Any]:
    """Observed allowance left before each window resets (as of the observation, not extrapolated)."""
    if obs is None:
        return {}
    out = {}
    for key, w in obs["payload"]["windows"].items():
        left = FULL_BP - w["used_bp"]
        reserve = policy.reserves_bp.get(key) if policy else None
        resets = parse_dt(w["resets_at"])
        out[key] = {"used_bp": w["used_bp"], "left_bp": left, "reserve_bp": reserve,
                    "usable_bp": None if reserve is None else max(0, left - reserve),
                    "resets_at": w["resets_at"], "seconds_to_reset": None if resets is None else _secs(now, resets)}
    return out


def runnable_too_large(store: Store, policy: PolicyConfig | None, obs: dict[str, Any] | None,
                       now: datetime, last_decision: dict[str, Any] | None) -> dict[str, Any]:
    """Report runnable tasks for which every registered slice exceeds the observed headroom (right now)."""
    from ..core.taskqueue import TaskQueue  # local import: avoids a cycle at module import time

    out: dict[str, Any] = {"reported": False, "tasks": []}
    if policy is None or last_decision is None:
        return out
    wanted = {"insufficient_window", "daily_cap"} & set(last_decision["reasons"])
    if last_decision["action"] != "wait" or not wanted or last_decision["detail"].get("runnable", 0) < 1:
        return out
    scope = store.one("SELECT scope_id FROM scope LIMIT 1")
    if scope is None or obs is None:
        return out
    queue = TaskQueue(store, None)  # type: ignore[arg-type]  # read-only use: candidates() needs no clock
    for cand in queue.candidates(scope.scope_id):
        if not cand.dependencies_satisfied or (cand.retry_at and cand.retry_at > now):
            continue
        smallest = min(cand.slices, key=lambda s: sum(s.estimates_bp.values()))
        windows = {}
        for key, est in smallest.estimates_bp.items():
            w = obs["payload"]["windows"].get(key)
            if w is None:
                continue
            headroom = FULL_BP - policy.reserves_bp.get(key, 0) - w["used_bp"]
            windows[key] = {"estimate_bp": est, "headroom_bp": max(0, headroom), "fits": est <= headroom}
        out["tasks"].append({"task_id": cand.task_id, "smallest_slice": smallest.name, "windows": windows})
    out["reported"] = bool(out["tasks"]) and all(not all(w["fits"] for w in t["windows"].values()) for t in out["tasks"])
    out["blocking_reasons"] = sorted(wanted)
    return out


def compute_metrics(store: Store, now: datetime, policy: PolicyConfig | None = None, *,
                    since: datetime | None = None) -> dict[str, Any]:
    tasks = store.all("SELECT state, COUNT(*) AS n FROM task GROUP BY state")
    states = {r.state: r.n for r in tasks}
    attempts = store.all("SELECT * FROM attempt ORDER BY claimed_at")
    if since is not None:
        attempts = [a for a in attempts if parse_dt(a.claimed_at) >= since]
    started = [a for a in attempts if a.terminal_status is not None]
    results = [loads(a.result_json, {}) or {} for a in started]
    checkpoints = sum(1 for r in results if (r.get("result") or {}).get("status") == "checkpointed"
                      and r.get("turn_status") == "completed")
    completions = sum(1 for r in results if (r.get("result") or {}).get("status") == "completed")
    failures = sum(1 for r in results if r.get("failure") is not None or r.get("turn_status") != "completed")
    active_s = sum(_secs(parse_dt(a.claimed_at), parse_dt(a.terminal_at)) for a in started)
    settle_s = sum(_secs(parse_dt(a.terminal_at), parse_dt(a.updated_at)) for a in started if a.phase == "resolved")
    crossings: Counter[str] = Counter()
    for a in attempts:
        for r in loads(a.diagnostics_json, {}).get("interrupt_reasons", []):
            if r in RESERVE_CROSSING_REASONS:
                crossings[r] += 1

    decisions = [_load(r) for r in store.all("SELECT * FROM decision ORDER BY id")]
    if since is not None:
        decisions = [d for d in decisions if d["at_dt"] >= since]
    spans = decision_spans(decisions, now)
    by_category: Counter[str] = Counter()
    seconds_by_category: Counter[str] = Counter()
    blocked_readings_s = 0.0
    readings_by_reason: Counter[str] = Counter()
    quota_s = too_large_s = dispatch_gap_s = 0.0
    skipped: Counter[str] = Counter()
    skipped_for_lower: int = 0
    too_large_decisions = 0
    for d, secs in spans:
        cats = sorted({category(r) for r in d["reasons"]})
        for c in cats:
            by_category[c] += 1
            if d["action"] != "dispatch":
                seconds_by_category[c] += secs
        for task_id, rs in d["detail"].get("task_blocks", {}).items():
            for r in rs:
                skipped[r] += 1
            if d["action"] == "dispatch":
                skipped_for_lower += 1
        if d["action"] == "dispatch":
            claim = next((a for a in attempts if a.task_id == d["task_id"] and parse_dt(a.claimed_at) >= d["at_dt"]), None)
            if claim is not None:
                dispatch_gap_s += _secs(d["at_dt"], parse_dt(claim.claimed_at))
            continue
        if READING_REASONS & set(d["reasons"]):
            blocked_readings_s += secs
            for r in READING_REASONS & set(d["reasons"]):
                readings_by_reason[r] += secs
        if "insufficient_window" in d["reasons"] or "daily_cap" in d["reasons"]:
            quota_s += secs
            if d["detail"].get("runnable", 0) > 0:
                too_large_s += secs
                too_large_decisions += 1

    ledger = Counter(r.status for r in store.all("SELECT status FROM ledger"))
    unresolved = store.all("SELECT attempt_id, phase, settlement_state, recovery_reason FROM attempt"
                           " WHERE phase NOT IN ('resolved','released')")
    last_decision = decisions[-1] if decisions else None
    if last_decision is None:
        row = store.one("SELECT * FROM decision ORDER BY id DESC LIMIT 1")
        last_decision = _load(row) if row is not None else None
    obs_any = latest_observation(store)
    obs_valid = latest_valid_observation(store)
    return {
        "since": since.isoformat() if since else None,
        "tasks": {"by_state": states, "completed": states.get("succeeded", 0), "failed": states.get("failed", 0),
                  "cancelled": states.get("cancelled", 0), "expired": states.get("expired", 0),
                  "blocked": states.get("blocked", 0)},
        "attempts": {"started_turns": len(started), "validated_checkpoints": checkpoints,
                     "validated_completions": completions, "failed_or_interrupted_turns": failures},
        "time_s": {"active_turn": round(active_s, 3), "settlement": round(settle_s, 3),
                   "dispatch_gap": round(dispatch_gap_s, 3),
                   "runnable_with_fitting_budget": round(active_s + dispatch_gap_s, 3),
                   "blocked_by_quota": round(quota_s, 3),
                   "blocked_by_readings": round(blocked_readings_s, 3),
                   "blocked_by_readings_by_reason": {k: round(v, 3) for k, v in sorted(readings_by_reason.items())},
                   "runnable_but_every_slice_too_large": round(too_large_s, 3),
                   "waiting_by_category": {k: round(v, 3) for k, v in sorted(seconds_by_category.items())}},
        "decisions": {"total": len(decisions), "by_category": dict(sorted(by_category.items())),
                      "dispatch": sum(1 for d in decisions if d["action"] == "dispatch"),
                      "too_large_decisions": too_large_decisions},
        "skipped_candidates": {"by_reason": dict(sorted(skipped.items())),
                               "skipped_for_lower_ranked_dispatch": skipped_for_lower},
        "reserve_crossings": {"total": sum(crossings.values()), "by_reason": dict(sorted(crossings.items()))},
        "settlements": {"ledger_by_status": dict(sorted(ledger.items())),
                        "outstanding": [dict(r) for r in unresolved], "unavailable": ledger.get("unavailable", 0),
                        "reconciled": ledger.get("reconciled", 0)},
        "allowance_left": allowance_left(obs_valid, policy, now),
        "latest_observation_kind": obs_any["kind"] if obs_any else None,
        "runnable_every_slice_too_large": runnable_too_large(store, policy, obs_valid, now, last_decision),
    }
