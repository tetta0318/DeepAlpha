"""Supervised live runner (P3.3): `python -m allowance_scheduler.live {plan,identity,run}`.

`plan` validates a task submission offline and prints what a run would do and spend. `identity`
runs `account/read` once and prints the identity fingerprint to pin. `run` starts
`codex app-server`, checks the live gate, enqueues the submission and runs the Phase 2 worker with
the real `CodexExecutor`, for at most `--max-turns` started turns. It never starts anything
without `--confirm-live`.

Stopping: Ctrl-C (SIGINT) once makes the runner mark the scope stopped through a second database
connection; the worker then interrupts the active turn, waits for terminal evidence, settles and
exits. A second Ctrl-C aborts immediately and leaves the attempt outstanding for recovery.

`--supervised-run` is the operator's statement that they are watching this run. It waives exactly
three recorded-evidence reasons (`profile_unverified`, `included_only_unverified`,
`supervised_turn_unverified`) that only a supervised turn can establish. Every other gate reason
(binary, schema digest, mapping revision, identity, live `ordinaryUsageAllowed`, stale or missing
observation) still refuses. The runner never edits `contract/status.json`.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable, Sequence

from . import __version__
from .appserver import AppServerClient, AppServerError, SubprocessTransport
from .codex_executor import CodexExecutor, GuardedClient, check_live_gate
from .codex_quota import AccountIdentity, CodexQuotaReader, QuotaMapping, check_identity
from .config import WINDOW_POLICY_ENV, _env_value
from .contract import (
    INCLUDED_ONLY_UNVERIFIED,
    PROFILE_UNVERIFIED,
    SUPERVISED_TURN_UNVERIFIED,
    ContractError,
    ContractStatus,
    ExecutionProfile,
    load_status,
)
from .interfaces import Clock, QuotaObservation, SystemClock
from .policy import PolicyConfig, all_days_profile
from .probe import APP_SERVER_ARGS, schema_digest
from .settlement import SettlementConfig
from .store import Store
from .taskqueue import RetryPolicy, TaskQueue
from .worker import StepKind, Worker
from .workload_impls import build_registry, executor_policy_for, worker_config_for
from .workloads import SubmissionError, WorkloadRegistry, parse_task_submission

MAPPING = QuotaMapping("codex-0.163.0-r1", "codex", {"short": 300, "weekly": 10080})
WAIVABLE = (PROFILE_UNVERIFIED, INCLUDED_ONLY_UNVERIFIED, SUPERVISED_TURN_UNVERIFIED)
SCOPE = "default"

TransportFactory = Callable[[Sequence[str]], Any]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m allowance_scheduler.live", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("plan", "identity", "run"):
        p = sub.add_parser(name)
        p.add_argument("--codex-command", default=None, help="Codex executable, e.g. 'codex' (required for identity/run)")
        if name == "identity":
            continue
        p.add_argument("--submission", required=True, help="task submission JSON file (docs/03-execution.md)")
        p.add_argument("--state-dir", required=True, help="holds scheduler.db (outside any task-writable root)")
        p.add_argument("--workspace-root", required=True, help="document-synthesis source root (read-only)")
        p.add_argument("--artifact-root", required=True)
        p.add_argument("--worktree-root", default=None, help="deepalpha-dev worktree root (default <state-dir>/worktrees)")
        p.add_argument("--repository", action="append", default=[], metavar="NAME=PATH")
        p.add_argument("--model", required=True)
        p.add_argument("--effort", required=True)
        p.add_argument("--service-tier", default="default", help='"default" is standard speed')
        p.add_argument("--timezone", required=True)
        p.add_argument("--reserve-short-bp", type=int, default=1000)
        p.add_argument("--reserve-weekly-bp", type=int, default=1000)
        p.add_argument("--daily-cap-bp", type=int, default=None)
        p.add_argument("--run-before-weekly-reset-hours", type=float, default=None,
                       help="dispatch only within this many hours before the weekly reset (default: no limit)")
        p.add_argument("--short-tail-minutes", type=float, default=None,
                       help="dispatch only within this many minutes before the short reset (default: no limit)")
        p.add_argument("--short-reset-margin-s", type=float, default=None,
                       help="interrupt turns this long before the short reset (default 60)")
        p.add_argument("--kickstart", choices=("true", "false"), default=None,
                       help="start an idle short window with one small turn (default false)")
        p.add_argument("--kickstart-max-short-bp", type=int, default=None, help="largest short estimate to kickstart with (300)")
        p.add_argument("--kickstart-retry-after-s", type=float, default=None, help="re-kickstart after this long (900)")
        p.add_argument("--kickstart-max-attempts", type=int, default=None, help="consecutive kickstarts allowed (3)")
        p.add_argument("--max-turns", type=int, default=1, help="started-turn cap for the task (default 1)")
        p.add_argument("--out", default=None, help="write the run summary JSON here")
        if name == "run":
            p.add_argument("--contract", required=True, help="path to contract/status.json")
            p.add_argument("--identity-fingerprint", required=True, help="from `identity`")
            p.add_argument("--confirm-live", action="store_true", help="required to start Codex and spend allowance")
            p.add_argument("--supervised-run", action="store_true", help="waive the three supervised-only reasons")
            p.add_argument("--max-steps", type=int, default=50)
    return parser


def _registry(args: argparse.Namespace) -> WorkloadRegistry:
    repos = {}
    for item in args.repository:
        name, _, path = item.partition("=")
        if not name or not path:
            raise SystemExit(f"--repository expects NAME=PATH, got {item!r}")
        repos[name] = path
    worktrees = args.worktree_root or os.path.join(args.state_dir, "worktrees")
    return build_registry(
        document_root=args.workspace_root, artifact_root=args.artifact_root, worktree_root=worktrees,
        repositories=repos, execution=ExecutionProfile(args.model, args.effort, args.service_tier),
        retry=RetryPolicy(failure_retry_limit=0, transient_retry_limit=0, max_started_turns=args.max_turns))


def _policy(args: argparse.Namespace) -> PolicyConfig:
    cfg = all_days_profile(args.timezone, {"short": args.reserve_short_bp, "weekly": args.reserve_weekly_bp},
                           revision="live-supervised-1", scope_id=SCOPE, mapping_revision=MAPPING.revision,
                           weekly_window_key="weekly")
    values: dict[str, Any] = {}
    if args.daily_cap_bp is not None:
        values["daily_cap_bp"] = args.daily_cap_bp
    for key in WINDOW_POLICY_ENV:  # command-line value first, the SCHED_* environment overrides it
        given = getattr(args, key, None)
        if given is not None:
            values[key] = (given == "true") if key == "kickstart" else given
        raw = os.environ.get(WINDOW_POLICY_ENV[key])
        if raw is not None:
            values[key] = _env_value(key, raw)
    return replace(cfg, **values) if values else cfg


def _load_submission(path: str, registry: WorkloadRegistry):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return parse_task_submission(data, registry, scope_id=SCOPE)


def describe_plan(args: argparse.Namespace, registry: WorkloadRegistry, request) -> dict[str, Any]:
    profile = registry.get(request.workload_kind, request.workload_version).profile  # type: ignore[union-attr]
    return {
        "workload": f"{request.workload_kind} v{request.workload_version}",
        "slices_in_preference_order": [{"name": s.name, "estimates_bp": dict(s.estimates_bp)} for s in request.slices],
        "execution_profile": {"model": args.model, "effort": args.effort, "service_tier": args.service_tier},
        "sandbox": profile.sandbox, "network": profile.network,
        "turn_timeout_s": profile.timeout_s, "max_started_turns": request.retry.max_started_turns,
        "failure_retry_limit": request.retry.failure_retry_limit,
        "spend": f"at most {request.retry.max_started_turns} turn(s) of included allowance; no credits, no reset "
                 "credits, no account or billing changes (enforced by the adapter's method allowlist)",
        "stop": "Ctrl-C once: interrupt, settle and exit. Ctrl-C twice: abort, leaving the attempt outstanding.",
    }


def _spawn(command: str, factory: TransportFactory | None) -> Any:
    argv = [*shlex.split(command), *APP_SERVER_ARGS]
    return factory(argv) if factory is not None else SubprocessTransport(argv)


def _codex_version(command: str) -> str:
    proc = subprocess.run([*shlex.split(command), "--version"], capture_output=True, text=True, timeout=60, check=False)
    return proc.stdout.strip()


def _codex_schema_digest(command: str) -> str:
    with tempfile.TemporaryDirectory(prefix="codex-schema-") as tmp:
        subprocess.run([*shlex.split(command), "app-server", "generate-json-schema", "--out", tmp],
                       capture_output=True, timeout=180, check=True)
        return schema_digest(tmp)[0]


def cmd_identity(args, *, transport_factory: TransportFactory | None = None, out=None) -> int:
    out = out or sys.stdout
    if not args.codex_command:
        print("--codex-command is required", file=sys.stderr)
        return 2
    print("identity: starts `codex app-server`, runs initialize and account/read only (no turn, no allowance).",
          file=out)
    client = AppServerClient(_spawn(args.codex_command, transport_factory))
    try:
        client.initialize("allowance-scheduler-live", __version__)
        account = GuardedClient(client).request("account/read", {"refreshToken": False}, 15.0)
    except AppServerError as exc:
        print(f"identity: failed ({type(exc).__name__})", file=sys.stderr)
        return 1
    finally:
        client.close()
    clock = SystemClock()
    ident = check_identity(account, None, scope_id=SCOPE, requested_at=clock.now(), received_at=clock.now())
    if not isinstance(ident, AccountIdentity):
        print(f"identity: not usable ({ident.kind.value}: {ident.detail})", file=sys.stderr)
        return 1
    print(json.dumps({"account_type": ident.account_type, "plan_type": ident.plan_type,
                      "fingerprint": ident.fingerprint}), file=out)
    return 0


def cmd_plan(args, *, out=None) -> int:
    out = out or sys.stdout
    registry = _registry(args)
    try:
        request = _load_submission(args.submission, registry)
    except (SubmissionError, OSError, ValueError) as exc:
        print(f"plan: submission refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(describe_plan(args, registry, request), indent=2), file=out)
    return 0


def gate_with_waivers(status: ContractStatus, supervised: bool, **kw: Any):
    gate = check_live_gate(status, **kw)
    if not supervised:
        return gate, ()
    waived = tuple(r for r in gate.reasons if r in WAIVABLE)
    remaining = tuple(r for r in gate.reasons if r not in WAIVABLE)
    return replace(gate, allowed=not remaining, reasons=remaining), waived


def cmd_run(args, *, transport_factory: TransportFactory | None = None, clock: Clock | None = None,
            version_fn: Callable[[str], str] = _codex_version,
            digest_fn: Callable[[str], str] = _codex_schema_digest, out=None) -> int:
    out = out or sys.stdout
    clock = clock or SystemClock()
    registry = _registry(args)
    try:
        request = _load_submission(args.submission, registry)
        status = load_status(args.contract)
        policy = _policy(args)  # validated before Codex starts (invalid settings or SCHED_* values refuse)
    except (SubmissionError, ContractError, OSError, ValueError) as exc:
        print(f"run: refused before starting Codex: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(describe_plan(args, registry, request), indent=2), file=out)
    if not args.codex_command or not args.confirm_live:
        print("run: not started. Pass --codex-command and --confirm-live to start Codex and spend allowance.",
              file=sys.stderr)
        return 2
    execution = ExecutionProfile(args.model, args.effort, args.service_tier)
    observed_version, observed_digest = version_fn(args.codex_command), digest_fn(args.codex_command)
    client = AppServerClient(_spawn(args.codex_command, transport_factory))
    stopper: Store | None = None
    store: Store | None = None
    worker: Worker | None = None
    try:
        client.initialize("allowance-scheduler-live", __version__)
        reader = CodexQuotaReader(client, MAPPING, clock, pinned_fingerprint=args.identity_fingerprint)

        def evaluate():
            return gate_with_waivers(
                status, args.supervised_run, client=client, profile=execution, observed_version=observed_version,
                observed_schema_digest=observed_digest, pinned_fingerprint=args.identity_fingerprint,
                observation=reader.read(SCOPE, MAPPING.revision), clock=clock, scope_id=SCOPE)

        gate, waived = evaluate()
        print(json.dumps({"gate_allowed": gate.allowed, "refusal_reasons": list(gate.reasons),
                          "waived_by_supervised_run": list(waived)}), file=out)
        if not gate.allowed:
            print("run: the live gate refused; nothing was dispatched.", file=sys.stderr)
            return 3

        def guard() -> str | None:
            g, _ = evaluate()
            return None if g.allowed else ",".join(g.reasons)

        os.makedirs(args.state_dir, exist_ok=True)
        db = os.path.join(args.state_dir, "scheduler.db")
        store = Store(db)
        queue = TaskQueue(store, clock)
        executor = CodexExecutor(client, executor_policy_for(registry), clock=clock, dispatch_guard=guard)
        worker = Worker(store, SCOPE, policy, reader, executor, registry.as_mapping(), clock,
                        settlement=SettlementConfig(), rng=random.Random(), worker_config=worker_config_for(registry))
        task = queue.enqueue(request, workloads=registry.as_mapping())
        stopper = Store(db)  # separate connection for the signal handler

        def on_sigint(signum, frame):  # noqa: ARG001
            print("\nrun: stop requested; interrupting and settling (Ctrl-C again aborts).", file=sys.stderr)
            signal.signal(signal.SIGINT, signal.default_int_handler)
            TaskQueue(stopper, clock).set_stopped(SCOPE, True, "operator", "SIGINT during supervised run")

        previous = signal.signal(signal.SIGINT, on_sigint) if _in_main_thread() else None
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
        client.close()
        for s in (stopper, store):
            if s is not None:
                s.close()


def _in_main_thread() -> bool:
    import threading
    return threading.current_thread() is threading.main_thread()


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


def main(argv: Sequence[str] | None = None, **kwargs: Any) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "identity":
        return cmd_identity(args, **kwargs)
    if args.command == "plan":
        return cmd_plan(args)
    return cmd_run(args, **kwargs)


if __name__ == "__main__":
    raise SystemExit(main())
