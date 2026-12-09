"""`scheduler status`: persisted task and attempt states, reasons, ledger, policy revision, metrics.
Public: add_parser, cmd_status. May import every package; no other package imports ops.
"""

from __future__ import annotations

import argparse
from typing import Callable

from datetime import datetime, timezone
from typing import Any

from ...core.policy import KICKSTART_PROJECT, Action, decide
from ...core.store import SchemaError, loads, parse_dt
from ...core.taskqueue import TaskQueue
from ..estimates import active_catalog
from ..metrics import compute_metrics, latest_observation
from ..revisions import ledger_today
from ..reasons import categories
from .env import Env, decision_dict, policy_for_read, window_settings
from .output import EXIT_FAIL, EXIT_USAGE, CliError

def cmd_status(env: Env) -> int:
    cfg, rep, args = env.cfg, env.rep, env.args
    clock = env.readonly_clock()
    now = clock.now()
    try:
        store = env.open_store(readonly=True)
    except SchemaError as exc:
        raise CliError("schema_outdated", str(exc), EXIT_FAIL)
    base: dict[str, Any] = {"config": cfg.path, "provider": cfg.provider, "now": now.isoformat(),
                            "state_dir": cfg.state_dir, "database": cfg.db_path}
    if store is None:
        return rep.result({**base, "initialized": False, "configured_policy_revision": cfg.policy.revision,
                           "tasks": {"counts": {}, "list": []},
                           "decision": None, "reasons": ["empty_queue"], "categories": ["empty_queue"]})
    try:
        policy, pstate = policy_for_read(cfg, store)
        scope = pstate.scope_id if pstate and pstate.scope_id else None
        counts = {r.state: r.n for r in store.all(
            "SELECT state, COUNT(*) AS n FROM task WHERE project_id<>? GROUP BY state", (KICKSTART_PROJECT,))}
        states = ("queued", "active", "blocked") if not args.all else None
        rows = store.all("SELECT * FROM task WHERE project_id<>? ORDER BY created_at, task_id", (KICKSTART_PROJECT,))
        kickstarts = [{"kind": "kickstart", "task_id": t.task_id, "state": t.state, "created_at": t.created_at,
                       "started_turns": t.started_turns, "workload": f"{t.workload_kind} v{t.workload_version}"}
                      for t in store.all("SELECT * FROM task WHERE project_id=? ORDER BY created_at, task_id",
                                         (KICKSTART_PROJECT,))]
        kick_row = store.one("SELECT * FROM kickstart_state WHERE scope_id=?", (scope,)) if scope else None
        task_list = []
        for t in rows:
            if states is not None and t.state not in states:
                continue
            last = store.one("SELECT reason FROM task_transition WHERE task_id=? ORDER BY id DESC LIMIT 1", (t.task_id,))
            attempts = store.all("SELECT a.ordinal, a.slice_name, a.phase, a.terminal_status, a.settlement_state,"
                                 " a.recovery_reason, a.attempt_id, a.policy_revision, l.charged_bp, l.reserved_bp"
                                 " FROM attempt a LEFT JOIN ledger l ON l.attempt_id=a.attempt_id"
                                 " WHERE a.task_id=? ORDER BY a.ordinal", (t.task_id,))
            task_list.append({
                "task_id": t.task_id, "project_id": t.project_id, "workload": f"{t.workload_kind} v{t.workload_version}",
                "state": t.state, "priority": t.priority, "started_turns": t.started_turns,
                "checkpoint_revision": t.checkpoint_revision, "retry_at": t.retry_at, "cancel_requested": bool(t.cancel_requested),
                "reason": last.reason if last else None, "block": loads(t.block_json),
                "attempts": [{"ordinal": a.ordinal, "attempt_id": a.attempt_id, "slice": a.slice_name, "phase": a.phase,
                              "terminal_status": a.terminal_status, "settlement_state": a.settlement_state,
                              "recovery_reason": a.recovery_reason, "policy_revision": a.policy_revision,
                              "reserved_bp": a.reserved_bp, "charged_bp": a.charged_bp} for a in attempts]})
        d = store.one("SELECT * FROM decision ORDER BY id DESC LIMIT 1")
        decision = None
        reasons: list[str] = []
        if d is not None:
            reasons = loads(d.reasons_json, [])
            detail = loads(d.detail_json, {}) or {}
            decision = {"at": d.at, "action": d.action, "reasons": reasons, "categories": categories(reasons),
                        "next_check_at": d.next_check_at, "policy_revision": d.policy_revision, "task_id": d.task_id,
                        "slice": d.slice_name, "blocking_windows": detail.get("blocking_windows", []),
                        "queued": detail.get("queued"), "runnable": detail.get("runnable")}
        obs = latest_observation(store)
        observation = None
        if obs is not None:
            received = parse_dt(obs["received_at"])
            observation = {"kind": obs["kind"], "received_at": obs["received_at"],
                           "source_age_s": round(max(0.0, (now - received).total_seconds()), 3)}
            if obs["kind"] == "observation":
                observation["windows"] = {k: {"used_bp": w["used_bp"], "resets_at": w["resets_at"]}
                                          for k, w in obs["payload"]["windows"].items()}
            else:
                observation["failure"] = obs["payload"]["kind"]
        scope_row = store.one("SELECT * FROM scope WHERE scope_id=?", (scope,)) if scope else None
        outstanding = store.outstanding_attempt(scope) if scope else None
        current = None
        if scope_row is not None:
            queue = TaskQueue(store, clock)
            pre = decide(policy, queue.durable_state(scope, policy, now), queue.candidates(scope), None, now,
                         clock.monotonic())
            if pre.action in (Action.WAIT, Action.REFUSE):  # needs no provider read: the current explanation
                current = decision_dict(pre)
                reasons = [r.value for r in pre.reasons]
        if outstanding is not None and "attempt_outstanding" not in reasons:
            reasons = [*reasons, "attempt_outstanding"]
        today = ledger_today(store, scope, policy, now) if scope else None
        cap = policy.daily_cap_bp
        unsettled = store.all("SELECT a.attempt_id, a.phase, a.settlement_state, a.recovery_reason, l.reserved_bp, l.status"
                              " FROM attempt a JOIN ledger l ON l.attempt_id=a.attempt_id"
                              " WHERE a.phase NOT IN ('resolved','released')")
        data: dict[str, Any] = {
            **base, "initialized": True, "scope_id": scope,
            "policy": {"active_revision": pstate.active_revision if pstate else None,
                       "configured_revision": cfg.policy.revision,
                       "config_policy_pending": bool(pstate and pstate.active_revision != cfg.policy.revision),
                       "timezone": policy.timezone, "allowed_days": sorted(policy.allowed_days),
                       "reserves_bp": dict(policy.reserves_bp), "daily_cap_bp": cap,
                       "weekly_window_key": policy.weekly_window_key,
                       "window_settings": window_settings(cfg, policy, pstate),
                       "kickstart_state": {"enabled": policy.kickstart, "fired": bool(kick_row and kick_row.fired),
                                           "consecutive_attempts": int(kick_row.attempts) if kick_row else 0,
                                           "finished_at": kick_row.finished_at if kick_row else None,
                                           "count": int(kick_row.kickstarts) if kick_row else 0,
                                           "last_fired_at": kick_row.fired_at if kick_row else None,
                                           "recent": kickstarts[-5:]}},
            "control": {"paused": bool(scope_row and scope_row.paused), "stopped": bool(scope_row and scope_row.stopped)},
            "tasks": {"counts": counts, "list": task_list},
            "decision": decision, "current_evaluation": current,
            "next_check_at": (current or decision or {}).get("next_check_at"),
            "observation": observation,
            "ledger": None if today is None else {
                **today, "daily_cap_bp": cap,
                "cap_remaining_bp": None if cap is None else max(0, cap - today["charged_bp"] - today["reserved_bp"])},
            "outstanding_settlement": [dict(r) for r in unsettled],
            "reasons": reasons or (["empty_queue"] if not counts else []), "categories": categories(reasons),
            "catalog_revision": (active_catalog(store).revision if active_catalog(store) else None),
        }
        if scope_row is not None and scope_row.paused and "paused" not in data["reasons"]:
            data["reasons"].append("paused")
            data["categories"] = categories(data["reasons"])
        if args.metrics:
            since = None
            if args.since:
                try:
                    since = datetime.fromisoformat(args.since).astimezone(timezone.utc)
                except ValueError:
                    raise CliError("invalid_since", "--since must be an ISO-8601 instant with an offset", EXIT_USAGE)
            data["metrics"] = compute_metrics(store, now, policy, since=since)
        return rep.result(data)
    finally:
        store.close()


def add_parser(add: Callable[[str, str], argparse.ArgumentParser]) -> None:
    p = add("status", "persisted task and attempt states, reasons, ledger and policy revision")
    p.add_argument("--metrics", action="store_true", help="include utilization metrics")
    p.add_argument("--since", metavar="ISO", help="restrict metrics to activity since this instant")
    p.add_argument("--all", action="store_true", help="list terminal tasks too")


COMMANDS = {"status": cmd_status}
