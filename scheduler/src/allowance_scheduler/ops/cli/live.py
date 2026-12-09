"""`scheduler live {plan,identity,run}`: the supervised live runner (P3.3), configured by the instance config.

`plan` validates a task submission offline and prints what a run would do and spend. `identity` runs
`account/read` once and prints the identity fingerprint to pin (no config needed). `run` starts
`codex app-server`, checks the live gate, enqueues the submission and runs the worker with the real
executor for at most `--max-turns` started turns. It never starts anything without `--confirm-live`.

Stopping: Ctrl-C (SIGINT) once makes the runner mark the scope stopped through a second database
connection; the worker then interrupts the active turn, waits for terminal evidence, settles and
exits. A second Ctrl-C aborts immediately and leaves the attempt outstanding for recovery.

`--supervised-run` is the operator's statement that they are watching this run. It waives exactly
three recorded-evidence reasons (`profile_unverified`, `included_only_unverified`,
`supervised_turn_unverified`) that only a supervised turn can establish. Every other gate reason
still refuses. The runner never edits `contract/status.json`.
Public: add_parser, cmd_live. May import every package.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import threading
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

from ...codex.appserver import AppServerError
from ...codex.contract import (
    INCLUDED_ONLY_UNVERIFIED,
    PROFILE_UNVERIFIED,
    SUPERVISED_TURN_UNVERIFIED,
    ContractError,
    load_status,
)
from ...codex.quota import AccountIdentity
from ...core.store import Store
from ...core.taskqueue import RetryPolicy, TaskQueue
from ...core.worker import StepKind
from ...interfaces import Clock, SystemClock
from ...workloads.registry import SubmissionError, WorkloadRegistry, parse_task_submission
from ..config import InstanceConfig
from ..wiring import build_instance_registry, ensure_state_dir, fetch_identity, make_codex_provider, make_worker, open_store
from .env import Env, add_common_flags

WAIVABLE = (PROFILE_UNVERIFIED, INCLUDED_ONLY_UNVERIFIED, SUPERVISED_TURN_UNVERIFIED)


def add_parser(add: Callable[[str, str], argparse.ArgumentParser]) -> None:
    p = add("live", "supervised live runner: plan, identity, run (docs/03-execution.md, OPERATIONS.md)")
    sub = p.add_subparsers(dest="live_command", required=True)
    for name, help_ in (("plan", "validate a submission offline and print what a run would spend"),
                        ("identity", "account/read once; print the identity fingerprint to pin (no --config needed)"),
                        ("run", "start Codex and run one submission under supervision (needs --confirm-live)")):
        q = sub.add_parser(name, help=help_)
        add_common_flags(q, top=False)
        q.add_argument("--codex-command", default=None,
                       help="Codex executable, e.g. 'codex' (identity: required; others: default codex.command)")
        if name == "identity":
            continue
        q.add_argument("--submission", required=True, help="task submission JSON file (docs/03-execution.md)")
        q.add_argument("--max-turns", type=int, default=1, help="started-turn cap for the task (default 1)")
        q.add_argument("--out", default=None, help="write the run summary JSON here")
        if name == "run":
            q.add_argument("--confirm-live", action="store_true", help="required to start Codex and spend allowance")
            q.add_argument("--supervised-run", action="store_true", help="waive the three supervised-only reasons")
            q.add_argument("--max-steps", type=int, default=50)


def needs_config(args: argparse.Namespace) -> bool:
    return args.live_command != "identity"


def _registry(cfg: InstanceConfig, args: argparse.Namespace) -> WorkloadRegistry:
    retry = RetryPolicy(failure_retry_limit=0, transient_retry_limit=0, max_started_turns=args.max_turns)
    return build_instance_registry(cfg, retry=retry)[0]


def describe_plan(cfg: InstanceConfig, registry: WorkloadRegistry, request) -> dict[str, Any]:
    profile = registry.get(request.workload_kind, request.workload_version).profile  # type: ignore[union-attr]
    ex = cfg.execution
    return {
        "workload": f"{request.workload_kind} v{request.workload_version}",
        "slices_in_preference_order": [{"name": s.name, "estimates_bp": dict(s.estimates_bp)} for s in request.slices],
        "execution_profile": {"model": ex.model, "effort": ex.effort, "service_tier": ex.service_tier},
        "sandbox": profile.sandbox, "network": profile.network,
        "turn_timeout_s": profile.timeout_s, "max_started_turns": request.retry.max_started_turns,
        "failure_retry_limit": request.retry.failure_retry_limit,
        "spend": f"at most {request.retry.max_started_turns} turn(s) of included allowance; no credits, no reset "
                 "credits, no account or billing changes (enforced by the adapter's method allowlist)",
        "stop": "Ctrl-C once: interrupt, settle and exit. Ctrl-C twice: abort, leaving the attempt outstanding.",
    }


def _load_submission(path: str, registry: WorkloadRegistry, scope_id: str):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse_task_submission(data, registry, scope_id=scope_id)


def cmd_identity(env: Env) -> int:
    out, command = env.rep.out, env.args.codex_command
    if not command:
        print("--codex-command is required", file=sys.stderr)
        return 2
    print("identity: starts `codex app-server`, runs initialize and account/read only (no turn, no allowance).",
          file=out)
    try:
        ident = fetch_identity(command, transport_factory=env.kw.get("transport_factory"))
    except AppServerError as exc:
        print(f"identity: failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    if not isinstance(ident, AccountIdentity):
        print(f"identity: not usable ({ident.kind.value}: {ident.detail})", file=sys.stderr)
        return 1
    print(json.dumps({"account_type": ident.account_type, "plan_type": ident.plan_type,
                      "fingerprint": ident.fingerprint}), file=out)
    return 0


def cmd_plan(env: Env) -> int:
    cfg, args = env.cfg, env.args
    registry = _registry(cfg, args)
    try:
        request = _load_submission(args.submission, registry, cfg.policy.scope_id)
    except (SubmissionError, OSError, ValueError) as exc:
        print(f"plan: submission refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(describe_plan(cfg, registry, request), indent=2), file=env.rep.out)
    return 0


def cmd_run(env: Env) -> int:
    cfg, args, out = env.cfg, env.args, env.rep.out
    clock: Clock = env.kw.get("clock") or SystemClock()
    registry = _registry(cfg, args)
    try:
        if cfg.simulation:
            raise ValueError("live run needs the codex provider (the configuration selects the fake provider)")
        request = _load_submission(args.submission, registry, cfg.policy.scope_id)
        load_status(cfg.contract_status)  # type: ignore[arg-type]
    except (SubmissionError, ContractError, OSError, ValueError) as exc:
        print(f"run: refused before starting Codex: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(describe_plan(cfg, registry, request), indent=2), file=out)
    command = args.codex_command or cfg.codex_command
    if not command or not args.confirm_live:
        print("run: not started. Pass --confirm-live (and a Codex command) to start Codex and spend allowance.",
              file=sys.stderr)
        return 2
    policy = cfg.policy
    provider = make_codex_provider(
        cfg if command == cfg.codex_command else _with_command(cfg, command), policy, registry, need_executor=True,
        clock=clock, transport_factory=env.kw.get("transport_factory"), version_fn=env.kw.get("version_fn"),
        digest_fn=env.kw.get("digest_fn"), waivable=WAIVABLE if args.supervised_run else (),
        client_name="allowance-scheduler-live")
    stopper: Store | None = None
    store: Store | None = None
    worker = None
    try:
        assert provider.gate_detail_fn is not None
        gate, waived = provider.gate_detail_fn()
        print(json.dumps({"gate_allowed": gate.allowed, "refusal_reasons": list(gate.reasons),
                          "waived_by_supervised_run": list(waived)}), file=out)
        if not gate.allowed:
            print("run: the live gate refused; nothing was dispatched.", file=sys.stderr)
            return 3
        ensure_state_dir(cfg)
        store = open_store(cfg)
        assert store is not None
        queue = TaskQueue(store, clock)
        worker = make_worker(store, cfg, policy, registry, provider, "live", record_samples=False)
        task = queue.enqueue(request, workloads=registry.as_mapping())
        stopper = Store(cfg.db_path)  # separate connection for the signal handler

        def on_sigint(signum, frame):  # noqa: ARG001
            print("\nrun: stop requested; interrupting and settling (Ctrl-C again aborts).", file=sys.stderr)
            signal.signal(signal.SIGINT, signal.default_int_handler)
            TaskQueue(stopper, clock).set_stopped(policy.scope_id, True, "operator", "SIGINT during supervised run")

        in_main = threading.current_thread() is threading.main_thread()
        previous = signal.signal(signal.SIGINT, on_sigint) if in_main else None
        try:
            last = None
            for _ in range(args.max_steps):
                last = worker.run_once()
                if last.kind in (StepKind.WAIT, StepKind.REFUSE, StepKind.OUTSTANDING):
                    break
        finally:
            if previous is not None:
                signal.signal(signal.SIGINT, previous)
        summary = summarize(store, queue, task.task_id, last)
        print(json.dumps(summary, indent=2), file=out)
        if args.out:
            Path(args.out).write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        return 0 if summary["task_state"] == "succeeded" else 1
    finally:
        if worker is not None:
            worker.close()
        provider.close()
        for s in (stopper, store):
            if s is not None:
                s.close()


def _with_command(cfg: InstanceConfig, command: str) -> InstanceConfig:
    return replace(cfg, codex_command=command)


def summarize(store: Store, queue: TaskQueue, task_id: str, last: Any) -> dict[str, Any]:
    task = queue.get_task(task_id)
    attempts = queue.attempts(task_id)
    ledger = store.all("SELECT attempt_id, claim_day, reserved_bp, charged_bp, status FROM ledger ORDER BY attempt_id")
    artifacts: list[Any] = []
    for a in attempts:
        saved = json.loads(a.result_json) if a.result_json else {}
        artifacts += (saved.get("result") or {}).get("artifacts", [])
    return {
        "task_id": task_id, "task_state": task.state,
        "attempts": [{"ordinal": a.ordinal, "phase": a.phase, "turn_id": a.turn_id, "terminal": a.terminal_status,
                      "settlement": a.settlement_state, "recovery_reason": a.recovery_reason} for a in attempts],
        "ledger": [dict(r) for r in ledger], "artifacts": artifacts,
        "last_step": None if last is None else {"kind": last.kind.value, "reasons": list(last.reasons),
                                                 "next_check_at": last.next_check_at.isoformat()
                                                 if last.next_check_at else None},
    }


def cmd_live(env: Env) -> int:
    return {"identity": cmd_identity, "plan": cmd_plan, "run": cmd_run}[env.args.live_command](env)


COMMANDS = {"live": cmd_live}
