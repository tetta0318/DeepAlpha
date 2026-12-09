"""`scheduler run`: dry-run, one dispatch, or the supervised worker loop (also `--fake-provider`).
Public: add_parser, cmd_run. May import every package; no other package imports ops.
"""

from __future__ import annotations

import argparse
from typing import Callable

import signal
import threading
from datetime import datetime
from typing import Any

from ...codex.appserver import AppServerError
from ...core.lock import LockHeldError
from ...core.policy import Action, DurableState, decide
from ...core.store import Store, iso
from ...core.taskqueue import TaskQueue
from ...core.worker import StepKind, StepResult
from ...interfaces import Clock, SystemClock
from ..estimates import CatalogRefused, activate_catalog
from ..reasons import categories
from ..revisions import PolicyRefused, apply_policy
from ..wake import Waiter
from ..wiring import (
    Provider,
    build_instance_registry,
    ensure_state_dir,
    make_codex_provider,
    make_sim_provider,
    make_worker,
    stop_watcher,
)
from .env import Env, decision_dict, policy_for_read, step_dict
from .output import EXIT_CONFLICT, EXIT_FAIL, EXIT_OK, EXIT_REFUSED, EXIT_USAGE, CliError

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
        policy, pstate = policy_for_read(cfg, store)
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
                    out = {"dry_run": True, "decision": decision_dict(d), "quota_source": source, "mutations": mutations,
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
            out = {"dry_run": True, "decision": decision_dict(d), "quota_source": source, "mutations": mutations,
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
    args, rep = env.args, env.rep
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
        rep.event(step_dict(last, policy.revision))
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
               "last_step": step_dict(last, policy.revision) if last is not None else None,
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


def add_parser(add: Callable[[str, str], argparse.ArgumentParser]) -> None:
    p = add("run", "evaluate and dispatch: --dry-run, --once, or loop until stopped")
    p.add_argument("--dry-run", action="store_true", help="evaluate only: no turn, reservation, charge or state change")
    p.add_argument("--once", action="store_true", help="dispatch at most one eligible attempt, settle, exit")
    p.add_argument("--live-quota-read", action="store_true", help="with --dry-run: use read-only live quota reads")
    p.add_argument("--exit-when-empty", action="store_true", help="loop mode: exit when the queue is empty")


COMMANDS = {"run": cmd_run}
