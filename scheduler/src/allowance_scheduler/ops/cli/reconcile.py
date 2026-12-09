"""`scheduler reconcile`: record operator evidence and resolve an outstanding attempt.
Public: add_parser, cmd_reconcile. May import every package; no other package imports ops.
"""

from __future__ import annotations

import argparse
from typing import Callable

import json
from pathlib import Path

from ...core.lifecycle import reconcile_attempt
from ...core.lock import ExclusiveLock, LockHeldError
from ...core.store import StateConflict, StoreError
from ..estimates import active_catalog
from ..wiring import build_instance_registry, make_recorder
from .env import Env
from .output import EXIT_CONFLICT, EXIT_USAGE, CliError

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
        make_recorder(store, env.cfg, active_catalog(store).revision if active_catalog(store) else catalog.revision)(args.attempt_id)
        env.wake()
        return env.rep.result({"attempt_id": args.attempt_id, "task_state": res["task_state"], "reason": res["reason"],
                               "charged_bp": res["charged_bp"], "scope_id": scope,
                               "note": "reconcile never clears the need for a fresh, valid admission read"})
    finally:
        store.close()


def add_parser(add: Callable[[str, str], argparse.ArgumentParser]) -> None:
    p = add("reconcile", "record operator evidence and resolve an outstanding attempt")
    p.add_argument("attempt_id")
    p.add_argument("--evidence", required=True, metavar="FILE", help="JSON file with terminal_status evidence")
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", default="operator")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--charge-bp", type=int, metavar="BP", help="documented charged amount")
    g.add_argument("--proof-of-zero", action="store_true", help="evidence that nothing was consumed")
    g.add_argument("--conservative-charge-bp", type=int, metavar="BP", help="explicit conservative charge")


COMMANDS = {"reconcile": cmd_reconcile}
