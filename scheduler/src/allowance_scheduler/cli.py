"""Phase 4: the `scheduler` command line (docs/04-operations.md, OPERATIONS.md).

    scheduler [--config PATH] [--json] <command> ...

Commands: enqueue, status, run (--dry-run | --once | loop), pause, resume, cancel, reconcile,
migrate-policy, estimates (report | replay | mark-concurrent).

Output: with `--json` every command prints exactly one JSON object (`run` prints one object per
line: events, then a final `summary`). Every object has `schema`, `command`, `ok` and `simulation`.
Errors are `{"ok": false, "error": {"code", "message"}}` on stdout in JSON mode, on stderr otherwise.

Exit codes: 0 success; 1 operational failure; 2 invalid input, configuration or usage;
3 refused (live gate, policy guard, catalog guard); 4 conflict (worker lock held, state conflict).
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence, TextIO

from .appserver import AppServerError
from .config import WINDOW_POLICY_ENV, WINDOW_POLICY_KEYS, ConfigError, InstanceConfig, load_config
from .estimates import (
    Catalog,
    CatalogError,
    CatalogRefused,
    activate_catalog,
    active_catalog,
    estimates_report,
    key_label,
    mark_concurrent,
    parse_catalog,
    replay_catalog,
    sample_rows,
)
from .instance import (
    Provider,
    build_instance_registry,
    ensure_state_dir,
    make_codex_provider,
    make_sim_provider,
    make_worker,
    stop_watcher,
)
from .interfaces import Clock, FakeClock, SystemClock
from .lifecycle import reconcile_attempt
from .lock import ExclusiveLock, LockHeldError
from .metrics import compute_metrics, latest_observation
from .policy import KICKSTART_PROJECT, Action, DurableState, Decision, decide, local_day
from .reasons import categories
from .revisions import (
    PolicyRefused,
    apply_policy,
    current_policy,
    ledger_today,
    migrate_policy,
)
from .simulation import SIM_LABEL, ScenarioError, SimProvider, load_scenario
from .store import (
    IdempotencyConflict,
    InvalidTask,
    SchemaError,
    StateConflict,
    Store,
    StoreError,
    iso,
    loads,
    parse_dt,
)
from .taskqueue import TaskQueue
from .wake import Waiter, wake
from .worker import StepKind, StepResult
from .workloads import SubmissionError, parse_task_submission

SCHEMA = 1
EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_REFUSED, EXIT_CONFLICT = 0, 1, 2, 3, 4


class CliError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = EXIT_FAIL, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.exit_code, self.extra = code, exit_code, extra


# ------------------------------------------------------------------ reporting


def _fmt(obj: Any, indent: int = 0, out: list[str] | None = None) -> list[str]:
    lines = [] if out is None else out
    pad = "  " * indent
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                _fmt(v, indent + 1, lines)
            else:
                lines.append(f"{pad}{k}: {json.dumps(v) if isinstance(v, (dict, list)) else v}")
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}-")
                _fmt(item, indent + 1, lines)
            else:
                lines.append(f"{pad}- {item}")
    else:
        lines.append(f"{pad}{obj}")
    return lines


class Reporter:
    def __init__(self, command: str, as_json: bool, simulation: bool, out: TextIO, err: TextIO) -> None:
        self.command, self.as_json, self.simulation, self.out, self.err = command, as_json, simulation, out, err
        self._banner = False

    def _base(self, ok: bool) -> dict[str, Any]:
        base: dict[str, Any] = {"schema": SCHEMA, "command": self.command, "ok": ok, "simulation": self.simulation}
        if self.simulation:
            base["simulation_label"] = SIM_LABEL
        return base

    def _banner_once(self, stream: TextIO) -> None:
        if self.simulation and not self.as_json and not self._banner:
            print(f"*** {SIM_LABEL} ***", file=stream)
            self._banner = True

    def result(self, data: dict[str, Any], *, ok: bool = True, code: int = EXIT_OK) -> int:
        if self.as_json:
            print(json.dumps({**self._base(ok), **data}, sort_keys=True, default=str), file=self.out)
        else:
            self._banner_once(self.out)
            print("\n".join(_fmt(data)), file=self.out)
        self.out.flush()
        return code

    def event(self, data: dict[str, Any]) -> None:
        if self.as_json:
            print(json.dumps({**self._base(True), **data}, sort_keys=True, default=str), file=self.out)
        else:
            self._banner_once(self.out)
            name = data.get("event", "event")
            rest = {k: v for k, v in data.items() if k != "event"}
            print(f"[{name}] " + ", ".join(f"{k}={v}" for k, v in rest.items() if v not in (None, [], {})), file=self.out)
        self.out.flush()

    def error(self, code: str, message: str, exit_code: int, **extra: Any) -> int:
        if self.as_json:
            print(json.dumps({**self._base(False), "error": {"code": code, "message": message, **extra}},
                             sort_keys=True, default=str), file=self.out)
        else:
            self._banner_once(self.err)
            print(f"{self.command}: {code}: {message}", file=self.err)
        self.out.flush()
        return exit_code


# ------------------------------------------------------------------- helpers


def _decision_dict(d: Decision) -> dict[str, Any]:
    reasons = [r.value for r in d.reasons]
    return {"action": d.action.value, "reasons": reasons, "categories": categories(reasons),
            "blocking_windows": list(d.blocking_windows), "task_id": d.task_id, "slice": d.slice_name,
            "estimates_bp": dict(d.estimates_bp) if d.estimates_bp else None,
            "next_check_at": d.next_check_at.isoformat(), "policy_revision": d.policy_revision,
            "never_fit_task_ids": list(d.never_fit_task_ids), "kickstart": d.kickstart}


def _window_settings(cfg: InstanceConfig, policy, pstate) -> dict[str, Any]:
    """Applied time-window settings with their origin (env | file | default; `persisted` for an older active revision)."""
    stale = bool(pstate and pstate.active_revision and pstate.active_revision != cfg.policy.revision)
    return {k: {"value": getattr(policy, k), "env": WINDOW_POLICY_ENV[k],
                "source": "persisted" if stale else cfg.policy_sources.get(k, "default")}
            for k in WINDOW_POLICY_KEYS}


def _step_dict(r: StepResult, policy_revision: str) -> dict[str, Any]:
    task_reason = None
    reasons = list(r.reasons)
    if r.kind in (StepKind.RESOLVED, StepKind.RELEASED):  # free-text task transition reason, not a reason code
        task_reason, reasons = (reasons[0] if reasons else None), []
    out = {"event": "step", "kind": r.kind.value, "reasons": reasons, "categories": categories(reasons),
           "task_reason": task_reason,
           "task_id": r.task_id, "attempt_id": r.attempt_id, "task_state": r.task_state, "charged_bp": r.charged_bp,
           "next_check_at": r.next_check_at.isoformat() if r.next_check_at else None, "policy_revision": policy_revision}
    if r.decision is not None:
        out["decision"] = _decision_dict(r.decision)
        out["blocking_windows"] = list(r.decision.blocking_windows)
    return out


@dataclass
class Env:
    args: argparse.Namespace
    cfg: InstanceConfig
    rep: Reporter
    kw: dict[str, Any]

    def readonly_clock(self) -> Clock:
        """Time for commands that never advance it: the persisted simulated time, an injected clock, or the system."""
        if self.cfg.simulation:
            saved = SimProvider.saved_now(self.cfg.state_dir)
            return FakeClock(saved or load_scenario(self.scenario_path)["start"])
        return self.kw.get("clock") or SystemClock()

    @property
    def scenario_path(self) -> str | None:
        return getattr(self.args, "fake_provider", None) or self.cfg.fake_scenario

    def open_store(self, *, readonly: bool = False) -> Store | None:
        if readonly:
            if not os.path.exists(self.cfg.db_path):
                return None
            return Store(self.cfg.db_path, readonly=True)
        ensure_state_dir(self.cfg)
        return Store(self.cfg.db_path)

    def init_store(self, clock: Clock) -> tuple[Store, str]:
        """Open for writing; a fresh instance persists the configured policy as its first revision."""
        store = self.open_store()
        assert store is not None
        state = current_policy(store)
        if state.scope_id is None:
            apply_policy(store, self.cfg.policy, clock.now(), actor="init", reason="initial")
            state = current_policy(store)
        assert state.scope_id is not None
        return store, state.scope_id

    def wake(self) -> None:
        wake(self.cfg.wake_path)


# ------------------------------------------------------------------ commands


def cmd_enqueue(env: Env) -> int:
    cfg, rep = env.cfg, env.rep
    registry, catalog = build_instance_registry(cfg)
    try:
        raw = json.loads(Path(env.args.task).read_text(encoding="utf-8"))
    except OSError as exc:
        raise CliError("task_unreadable", f"cannot read {env.args.task!r}: {exc.strerror}", EXIT_USAGE)
    except json.JSONDecodeError as exc:
        raise CliError("task_invalid_json", f"task file is not valid JSON: {exc.msg}", EXIT_USAGE)
    clock = env.readonly_clock()
    store, scope = env.init_store(clock)
    try:
        try:
            request = parse_task_submission(raw, registry, scope_id=scope)
        except SubmissionError as exc:
            raise CliError("submission_invalid", str(exc), EXIT_USAGE)
        activate_catalog(store, catalog, scope, clock.now(), actor="enqueue")
        existing = store.one("SELECT task_id FROM task WHERE project_id=? AND idempotency_key=?",
                             (request.project_id, request.idempotency_key))
        try:
            task = TaskQueue(store, clock).enqueue(request, workloads=registry.as_mapping())
        except IdempotencyConflict as exc:
            raise CliError("idempotency_conflict", str(exc), EXIT_CONFLICT)
        except InvalidTask as exc:
            raise CliError("task_invalid", str(exc), EXIT_USAGE)
        env.wake()
        return rep.result({"task_id": task.task_id, "state": task.state, "duplicate": existing is not None,
                           "project_id": task.project_id, "workload": f"{task.workload_kind} v{task.workload_version}",
                           "slices": [{"name": s.name, "estimates_bp": dict(s.estimates_bp)} for s in task.slices],
                           "catalog_revision": catalog.revision, "scope_id": scope})
    finally:
        store.close()


def _policy_for_read(cfg: InstanceConfig, store: Store | None):
    state = current_policy(store) if store is not None else None
    if state is not None and state.active is not None:
        return state.active, state
    return cfg.policy, state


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
        policy, pstate = _policy_for_read(cfg, store)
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
                current = _decision_dict(pre)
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
                       "window_settings": _window_settings(cfg, policy, pstate),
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


def _simple_control(env: Env, name: str, paused: bool) -> int:
    clock = env.readonly_clock()
    store, scope = env.init_store(clock)
    try:
        cleared: list[str] = []
        if not paused:
            row = store.get_scope(scope)
            cleared = [n for n, v in (("paused", row.paused), ("stopped", row.stopped)) if v]
            if row.stopped:
                TaskQueue(store, clock).set_stopped(scope, False, env.args.actor, env.args.reason or name)
        TaskQueue(store, clock).set_paused(scope, paused, env.args.actor, env.args.reason or name)
        env.wake()
        return env.rep.result({"paused": paused, "cleared": cleared, "scope_id": scope, "reasons": ["paused"] if paused else [],
                               "note": "pause permits active settlement; resume still requires account and quota checks"
                               if paused else "resumed: the next evaluation still runs every quota and account check"})
    finally:
        store.close()


def cmd_pause(env: Env) -> int:
    return _simple_control(env, "pause", True)


def cmd_resume(env: Env) -> int:
    return _simple_control(env, "resume", False)


def cmd_cancel(env: Env) -> int:
    clock = env.readonly_clock()
    store, scope = env.init_store(clock)
    try:
        try:
            state = TaskQueue(store, clock).cancel(env.args.task_id, env.args.actor, env.args.reason or "cancel")
        except KeyError:
            raise CliError("unknown_task", f"no task {env.args.task_id!r}", EXIT_USAGE)
        env.wake()
        interruption = state == "active"
        return env.rep.result({"task_id": env.args.task_id, "state": state, "interruption_requested": interruption,
                               "note": "an active turn is interrupted; the final state follows the verified outcome and settlement"
                               if interruption else "task terminalized"})
    finally:
        store.close()


def cmd_reconcile(env: Env) -> int:
    args = env.args
    try:
        evidence = json.loads(Path(args.evidence).read_text(encoding="utf-8"))
    except OSError as exc:
        raise CliError("evidence_unreadable", f"cannot read {args.evidence!r}: {exc.strerror}", EXIT_USAGE)
    except json.JSONDecodeError as exc:
        raise CliError("evidence_invalid_json", f"evidence is not valid JSON: {exc.msg}", EXIT_USAGE)
    if not isinstance(evidence, dict):
        raise CliError("evidence_invalid", "evidence must be a JSON object", EXIT_USAGE)
    clock = env.readonly_clock()
    store, scope = env.init_store(clock)
    try:
        lock = ExclusiveLock(store.path)
        try:
            lock.acquire()
        except LockHeldError:
            raise CliError("worker_running", "stop the running worker before reconciling (it holds the worker lock)",
                           EXIT_CONFLICT)
        try:
            res = reconcile_attempt(store, clock.now(), args.attempt_id, evidence=evidence, reason=args.reason,
                                    actor=args.actor, charged_bp=args.charge_bp, proof_of_zero=args.proof_of_zero,
                                    conservative_charge_bp=args.conservative_charge_bp)
        except ValueError as exc:
            raise CliError("reconcile_invalid", str(exc), EXIT_USAGE)
        except StateConflict as exc:
            raise CliError("reconcile_conflict", str(exc), EXIT_CONFLICT)
        except StoreError as exc:
            raise CliError("unknown_attempt", str(exc), EXIT_USAGE)
        finally:
            lock.release()
        registry, catalog = build_instance_registry(env.cfg)
        from .instance import make_recorder
        make_recorder(store, env.cfg, active_catalog(store).revision if active_catalog(store) else catalog.revision)(args.attempt_id)
        env.wake()
        return env.rep.result({"attempt_id": args.attempt_id, "task_state": res["task_state"], "reason": res["reason"],
                               "charged_bp": res["charged_bp"], "scope_id": scope,
                               "note": "reconcile never clears the need for a fresh, valid admission read"})
    finally:
        store.close()


def cmd_migrate_policy(env: Env) -> int:
    clock = env.readonly_clock()
    store, scope = env.init_store(clock)
    try:
        try:
            res = migrate_policy(store, env.cfg.policy, clock.now(), actor=env.args.actor, reason=env.args.reason)
        except PolicyRefused as exc:
            raise CliError(exc.code, str(exc), EXIT_REFUSED, **exc.detail)
        env.wake()
        return env.rep.result({**res, "scope_id": env.cfg.policy.scope_id})
    finally:
        store.close()


# ---------------------------------------------------------------- estimates


def _window_key(cfg: InstanceConfig, policy=None) -> str:
    key = (policy or cfg.policy).weekly_window_key
    if key is None:
        raise CliError("no_weekly_window", "the policy has no weekly window, so no charge samples exist", EXIT_USAGE)
    return key


def cmd_estimates(env: Env) -> int:
    args, cfg = env.args, env.cfg
    sub = args.estimates_command
    if sub == "mark-concurrent":
        clock = env.readonly_clock()
        store, scope = env.init_store(clock)
        try:
            try:
                since = datetime.fromisoformat(args.since).astimezone(timezone.utc)
                until = datetime.fromisoformat(args.until).astimezone(timezone.utc)
            except ValueError:
                raise CliError("invalid_time", "--since and --until must be ISO-8601 instants with offsets", EXIT_USAGE)
            n = mark_concurrent(store, scope, since, until, args.reason, clock.now(), args.actor)
            return env.rep.result({"marked_samples": n, "since": since.isoformat(), "until": until.isoformat()})
        finally:
            store.close()
    store = env.open_store(readonly=True)
    try:
        policy, _ = _policy_for_read(cfg, store)
        window = _window_key(cfg, policy)
        rows = sample_rows(store) if store is not None else []
        _, effective = build_instance_registry(cfg)
        current = (active_catalog(store) if store is not None else None) or effective
        if sub == "report":
            data = estimates_report(rows, current, window, min_raise_overruns=args.min_raise_overruns,
                                    min_reduction_samples=args.min_reduction_samples)
            data["note"] = "suggestions are advisory and never applied automatically; there are no unattended decreases"
            return env.rep.result(data)
        # replay
        try:
            candidate = parse_catalog(json.loads(Path(args.catalog).read_text(encoding="utf-8")))
        except OSError as exc:
            raise CliError("catalog_unreadable", f"cannot read {args.catalog!r}: {exc.strerror}", EXIT_USAGE)
        except json.JSONDecodeError as exc:
            raise CliError("catalog_invalid_json", f"catalog is not valid JSON: {exc.msg}", EXIT_USAGE)
        source = "recorded"
        if args.samples:
            rows = _load_synthetic(args.samples)
            source = "synthetic"
        data = replay_catalog(rows, current, candidate, window)
        data["samples_source"] = source
        return env.rep.result(data)
    finally:
        if store is not None:
            store.close()


def _load_synthetic(path: str) -> list[dict[str, Any]]:
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError("samples_invalid", f"cannot load samples {path!r}: {type(exc).__name__}", EXIT_USAGE)
    items = raw.get("samples") if isinstance(raw, dict) else None
    if not isinstance(items, list) or not items:
        raise CliError("samples_invalid", "samples file must be an object with a non-empty samples list", EXIT_USAGE)
    out = []
    for i, s in enumerate(items):
        need = ("workload_kind", "workload_version", "slice_name", "quota_mapping", "execution_profile", "charged_bp")
        if not isinstance(s, dict) or any(k not in s for k in need):
            raise CliError("samples_invalid", f"samples[{i}] needs {list(need)}", EXIT_USAGE)
        out.append({"settlement_status": "settled", "concurrent_use": 0, "estimate_bp": s["charged_bp"], **s})
    return out


# ----------------------------------------------------------------------- run


def _sleep_seconds(result: StepResult, now: datetime, policy) -> float:
    if result.next_check_at is not None:
        return max(0.0, (result.next_check_at - now).total_seconds())
    return policy.max_capacity_recheck_s if result.kind is StepKind.OUTSTANDING else policy.idle_poll_s


def _dry_run(env: Env) -> int:
    cfg, args, rep = env.cfg, env.args, env.rep
    clock = env.readonly_clock()
    now = clock.now()
    store = env.open_store(readonly=True)
    mutations = "none: read-only database connection, no reservation, charge, dispatch or task-state change"
    try:
        policy, pstate = _policy_for_read(cfg, store)
        used_policy = policy
        scope = (pstate.scope_id if pstate and pstate.scope_id else policy.scope_id)
        state = DurableState()
        cands = []
        if store is not None and store.one("SELECT 1 FROM scope WHERE scope_id=?", (scope,)) is not None:
            queue = TaskQueue(store, clock)
            state = queue.durable_state(scope, used_policy, now)
            cands = queue.candidates(scope)
        provider: Provider | None = None
        source = "none"
        gate_info: dict[str, Any] | None = None
        try:
            registry, _ = build_instance_registry(cfg)
            if cfg.simulation:
                provider = make_sim_provider(cfg, used_policy, env.scenario_path, persist=False, need_executor=False)
                clock, source = provider.clock, "fixture:simulation"
            elif args.live_quota_read:
                provider = make_codex_provider(cfg, used_policy, registry, need_executor=False, clock=env.kw.get("clock"),
                                               transport_factory=env.kw.get("transport_factory"),
                                               version_fn=env.kw.get("version_fn"), digest_fn=env.kw.get("digest_fn"))
                clock, source = provider.clock, "live-readonly"
            d = decide(used_policy, state, cands, None, now, clock.monotonic())
            obs = None
            if d.action in (Action.READ_QUOTA, Action.REFRESH_QUOTA):
                if provider is None:
                    note = "no quota source selected: pass --fake-provider SCENARIO or --live-quota-read"
                    out = {"dry_run": True, "decision": _decision_dict(d), "quota_source": source, "mutations": mutations,
                           "policy_revision": used_policy.revision, "note": note,
                           "reasons": [r.value for r in d.reasons], "categories": categories(r.value for r in d.reasons)}
                    return rep.result(out)
                obs = provider.reader.read(used_policy.scope_id, used_policy.mapping_revision)
                now = clock.now()
                d = decide(used_policy, state, cands, obs, now, clock.monotonic())
            if provider is not None and provider.gate_fn is not None:
                g = provider.gate_fn()
                gate_info = {"live_run_would_be_allowed": g.allowed, "refusal_reasons": list(g.reasons),
                             "categories": categories(g.reasons)}
            reasons = [r.value for r in d.reasons]
            out = {"dry_run": True, "decision": _decision_dict(d), "quota_source": source, "mutations": mutations,
                   "policy_revision": used_policy.revision, "reasons": reasons, "categories": categories(reasons),
                   "would_dispatch": None if d.action is not Action.DISPATCH else {"task_id": d.task_id, "slice": d.slice_name,
                                                                                     "kickstart": d.kickstart,
                                                                                     "estimates_bp": dict(d.estimates_bp or {})},
                   "observation_kind": None if obs is None else type(obs).__name__, "gate": gate_info}
            return rep.result(out)
        finally:
            if provider is not None:
                provider.close()
    finally:
        if store is not None:
            store.close()


def cmd_run(env: Env) -> int:
    cfg, args, rep = env.cfg, env.args, env.rep
    if args.dry_run:
        if args.once:
            raise CliError("usage", "--dry-run and --once cannot be combined", EXIT_USAGE)
        return _dry_run(env)
    registry, catalog = build_instance_registry(cfg)
    ensure_state_dir(cfg)
    store = Store(cfg.db_path)
    provider: Provider | None = None
    worker = None
    watcher = flag = None
    stop = env.kw.get("stop_event") or threading.Event()
    prev_handlers: dict[int, Any] = {}
    policy = cfg.policy
    try:
        clock_for_init = env.readonly_clock()
        try:
            applied = apply_policy(store, cfg.policy, clock_for_init.now(), actor="run", reason="configuration")
            activated = activate_catalog(store, catalog, cfg.policy.scope_id, clock_for_init.now(), actor="run")
        except PolicyRefused as exc:
            raise CliError(exc.code, str(exc), EXIT_REFUSED, **exc.detail)
        except CatalogRefused as exc:
            raise CliError(exc.code, str(exc), EXIT_REFUSED)
        if cfg.simulation:
            provider = make_sim_provider(cfg, policy, env.scenario_path, persist=True)
        else:
            try:
                provider = make_codex_provider(cfg, policy, registry, need_executor=True, clock=env.kw.get("clock"),
                                               transport_factory=env.kw.get("transport_factory"),
                                               version_fn=env.kw.get("version_fn"), digest_fn=env.kw.get("digest_fn"))
            except (AppServerError, OSError, ValueError) as exc:
                raise CliError("provider_unavailable", f"cannot start the Codex provider: {type(exc).__name__}", EXIT_FAIL)
        clock = provider.clock
        try:
            worker = make_worker(store, cfg, policy, registry, provider, catalog.revision)
        except LockHeldError:
            raise CliError("worker_already_running", "another worker holds the lock for this database", EXIT_CONFLICT)
        stale = _clear_stale_stop(store, policy.scope_id, clock)  # we hold the worker lock: no other owner
        waiter = Waiter(cfg.wake_path, stop)
        watcher, flag = stop_watcher(cfg.db_path, policy.scope_id, stop, clock)
        if env.kw.get("install_signals", True) and threading.current_thread() is threading.main_thread():
            def on_signal(signum, frame):  # noqa: ARG001
                if stop.is_set() and signum == signal.SIGINT:
                    signal.signal(signal.SIGINT, signal.default_int_handler)  # a second Ctrl-C aborts
                stop.set()
            for sig in (signal.SIGINT, signal.SIGTERM):
                prev_handlers[sig] = signal.signal(sig, on_signal)
        rep.event({"event": "start", "policy_revision": policy.revision, "policy": applied["status"],
                   "catalog_revision": catalog.revision, "catalog": activated["status"],
                   "mode": "once" if args.once else "loop", "scope_id": policy.scope_id,
                   "estimate_decreases": activated["decreases"], "stale_stop_cleared": stale})
        return _run_loop(env, store, worker, provider, waiter, stop, policy)
    finally:
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)
        if flag is not None:
            flag["disarmed"] = True
            stop.set()
            if watcher is not None:
                watcher.join(timeout=5)
            if flag.get("set"):  # the stop flag was ours (shutdown request): clear it so a restart can admit work
                try:
                    TaskQueue(store, SystemClock()).set_stopped(policy.scope_id, False, "operator", "shutdown complete")
                except Exception:
                    pass
        if provider is not None:
            provider.save()
        if worker is not None:
            worker.close()
        if provider is not None:
            provider.close()
        store.close()


def _clear_stale_stop(store: Store, scope_id: str, clock: Clock) -> bool:
    """A `stopped` flag found while holding the worker lock was left by a dead worker (e.g. SIGKILL)."""
    row = store.one("SELECT stopped FROM scope WHERE scope_id=?", (scope_id,))
    if row is None or not row.stopped:
        return False
    now = clock.now()
    with store.tx() as c:
        c.execute("UPDATE scope SET stopped=0, updated_at=? WHERE scope_id=?", (iso(now), scope_id))
        store.operator_event(c, scope_id, now, "operator", "stale_stop_cleared",
                             "stopped flag left by a previous worker process", evidence={})
    return True


def _run_loop(env: Env, store: Store, worker, provider: Provider, waiter: Waiter, stop: threading.Event, policy) -> int:
    args, rep, cfg = env.args, env.rep, env.cfg
    clock = provider.clock
    refused_once = False
    ever_admitted = False
    last: StepResult | None = None
    reason = "stop"
    code = EXIT_OK
    while not stop.is_set():
        waiter.mark_seen()
        outstanding = store.outstanding_attempt(policy.scope_id)
        if outstanding is None and provider.gate_fn is not None:
            gate = provider.gate_fn()
            if not gate.allowed:
                reasons = list(gate.reasons)
                rep.event({"event": "refused", "reasons": reasons, "categories": categories(reasons),
                           "policy_revision": policy.revision, "note": "live gate not satisfied; nothing was dispatched"})
                if args.once or not ever_admitted:
                    rep.result({"event": "summary", "result": "refused", "reasons": reasons, "categories": categories(reasons),
                                "dispatched": False}, ok=False, code=EXIT_REFUSED)
                    return EXIT_REFUSED
                refused_once = True
                provider.save()
                _wait(env, provider, waiter, policy.idle_poll_s)
                continue
        ever_admitted = True
        if args.once:
            last = worker.step()
            for _ in range(5):
                if last.kind not in (StepKind.CONFLICT, StepKind.RELEASED):
                    break
                last = worker.step()
        else:
            last = worker.run_once()
        provider.save()
        rep.event(_step_dict(last, policy.revision))
        if args.once:
            reason = "once"
            break
        if args.exit_when_empty and last.kind in (StepKind.WAIT, StepKind.REFUSE) and "empty_queue" in last.reasons:
            reason = "empty_queue"
            break
        _wait(env, provider, waiter, _sleep_seconds(last, clock.now(), policy))
    if stop.is_set():
        rep.event({"event": "stopping", "note": "stop requested: admissions stopped, active turn interrupted and settled"})
    provider.save()
    summary = {"event": "summary", "result": "stopped" if stop.is_set() else reason, "dispatched": last is not None,
               "last_step": _step_dict(last, policy.revision) if last is not None else None,
               "policy_revision": policy.revision, "refused_since_start": refused_once}
    if provider.sim is not None:
        summary["simulated_now"] = clock.now().isoformat()
    return rep.result(summary, code=code)


def _wait(env: Env, provider: Provider, waiter: Waiter, seconds: float) -> None:
    """Sleep until the next check, a wake-up or a stop. A simulated clock advances by the elapsed simulated time."""
    seconds = max(0.0, min(seconds, 3600.0))
    sim = provider.sim
    if sim is None:
        waiter.wait(max(seconds, 0.05))
        return
    why, real = waiter.wait(max(seconds / sim.speed, 0.01))
    advance = seconds if why == "timeout" else min(seconds, real * sim.speed)
    if advance > 0:
        provider.clock.advance(advance)  # type: ignore[attr-defined]


# ---------------------------------------------------------------------- parser


def _common(p: argparse.ArgumentParser, *, top: bool) -> None:
    d: dict[str, Any] = {} if top else {"default": argparse.SUPPRESS}
    p.add_argument("--config", metavar="PATH", help="instance configuration file (required)", **({"default": None} if top else d))
    p.add_argument("--json", action="store_true", help="machine-readable output", **({} if top else d))
    p.add_argument("--fake-provider", metavar="SCENARIO", help="SIMULATION: use the offline fake provider with this scenario",
                   **({"default": None} if top else d))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scheduler", description="Allowance scheduler (see OPERATIONS.md)")
    _common(parser, top=True)
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_)
        _common(p, top=False)
        return p

    p = add("enqueue", "validate and insert a task submission (idempotent), then wake the worker")
    p.add_argument("task", help="task submission JSON file")
    p = add("status", "persisted task and attempt states, reasons, ledger and policy revision")
    p.add_argument("--metrics", action="store_true", help="include utilization metrics")
    p.add_argument("--since", metavar="ISO", help="restrict metrics to activity since this instant")
    p.add_argument("--all", action="store_true", help="list terminal tasks too")
    p = add("run", "evaluate and dispatch: --dry-run, --once, or loop until stopped")
    p.add_argument("--dry-run", action="store_true", help="evaluate only: no turn, reservation, charge or state change")
    p.add_argument("--once", action="store_true", help="dispatch at most one eligible attempt, settle, exit")
    p.add_argument("--live-quota-read", action="store_true", help="with --dry-run: use read-only live quota reads")
    p.add_argument("--exit-when-empty", action="store_true", help="loop mode: exit when the queue is empty")
    for name in ("pause", "resume"):
        p = add(name, f"{name} admissions (persisted, wakes the worker)")
        p.add_argument("--reason")
        p.add_argument("--actor", default="operator")
    p = add("cancel", "cancel a task (terminalize waiting work or request interruption of an active turn)")
    p.add_argument("task_id")
    p.add_argument("--reason")
    p.add_argument("--actor", default="operator")
    p = add("reconcile", "record operator evidence and resolve an outstanding attempt")
    p.add_argument("attempt_id")
    p.add_argument("--evidence", required=True, metavar="FILE", help="JSON file with terminal_status evidence")
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", default="operator")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--charge-bp", type=int, metavar="BP", help="documented charged amount")
    g.add_argument("--proof-of-zero", action="store_true", help="evidence that nothing was consumed")
    g.add_argument("--conservative-charge-bp", type=int, metavar="BP", help="explicit conservative charge")
    p = add("migrate-policy", "idle migration to the configured policy (scope, window mapping, timezone changes)")
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", default="operator")
    p = add("estimates", "estimate catalog: report overruns, replay candidates, mark concurrent use")
    es = p.add_subparsers(dest="estimates_command", required=True)
    for name, help_ in (("report", "overruns and suggested raises/reductions (advisory)"),
                        ("replay", "evaluate a candidate catalog without activating it"),
                        ("mark-concurrent", "mark samples that overlapped manual use as untrustworthy")):
        q = es.add_parser(name, help=help_)
        _common(q, top=False)
        if name == "report":
            q.add_argument("--min-raise-overruns", type=int, default=2)
            q.add_argument("--min-reduction-samples", type=int, default=10)
        elif name == "replay":
            q.add_argument("catalog", help="candidate catalog JSON")
            q.add_argument("--samples", metavar="FILE", help="synthetic samples instead of recorded outcomes")
        else:
            q.add_argument("--since", required=True)
            q.add_argument("--until", required=True)
            q.add_argument("--reason", required=True)
            q.add_argument("--actor", default="operator")
    return parser


COMMANDS: dict[str, Callable[[Env], int]] = {
    "enqueue": cmd_enqueue, "status": cmd_status, "run": cmd_run, "pause": cmd_pause, "resume": cmd_resume,
    "cancel": cmd_cancel, "reconcile": cmd_reconcile, "migrate-policy": cmd_migrate_policy, "estimates": cmd_estimates,
}


def main(argv: Sequence[str] | None = None, *, out: TextIO | None = None, err: TextIO | None = None,
         **kw: Any) -> int:
    """Entry point. Keyword-only extras are test seams: clock, transport_factory, version_fn, digest_fn,
    stop_event, install_signals, environ (the SCHED_* overrides; default: the process environment)."""
    out, err = out or sys.stdout, err or sys.stderr
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse already printed usage to stderr
        return EXIT_USAGE if exc.code not in (0, None) else EXIT_OK
    command = args.command if args.command != "estimates" else f"estimates {args.estimates_command}"
    as_json = bool(args.json)
    rep = Reporter(command, as_json, False, out, err)
    if not args.config:
        return rep.error("usage", "--config PATH is required", EXIT_USAGE)
    try:
        cfg = load_config(args.config, provider="fake" if args.fake_provider else None, environ=kw.get("environ"))
    except ConfigError as exc:
        return rep.error("invalid_config", str(exc), EXIT_USAGE)
    rep.simulation = cfg.simulation
    env = Env(args, cfg, rep, kw)
    try:
        return COMMANDS[args.command](env)
    except CliError as exc:
        return rep.error(exc.code, str(exc), exc.exit_code, **exc.extra)
    except (ConfigError, ScenarioError, CatalogError) as exc:
        return rep.error("invalid_config", str(exc), EXIT_USAGE)
    except (CatalogRefused, PolicyRefused) as exc:
        return rep.error(exc.code, str(exc), EXIT_REFUSED)
    except LockHeldError as exc:
        return rep.error("worker_already_running", str(exc), EXIT_CONFLICT)
    except SchemaError as exc:
        return rep.error("schema_outdated", str(exc), EXIT_FAIL)
    except KeyboardInterrupt:
        return rep.error("interrupted", "aborted", 130)


if __name__ == "__main__":
    raise SystemExit(main())
