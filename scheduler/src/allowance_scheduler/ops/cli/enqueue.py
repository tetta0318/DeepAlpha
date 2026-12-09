"""`scheduler enqueue`: validate a task submission and insert it (idempotent).
Public: add_parser, cmd_enqueue. May import every package; no other package imports ops.
"""

from __future__ import annotations

import argparse
from typing import Callable

import json
from pathlib import Path

from ...core.store import IdempotencyConflict, InvalidTask
from ...core.taskqueue import TaskQueue
from ...workloads.registry import SubmissionError, parse_task_submission
from ..estimates import activate_catalog
from ..wiring import build_instance_registry
from .env import Env
from .output import EXIT_CONFLICT, EXIT_USAGE, CliError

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


def add_parser(add: Callable[[str, str], argparse.ArgumentParser]) -> None:
    p = add("enqueue", "validate and insert a task submission (idempotent), then wake the worker")
    p.add_argument("task", help="task submission JSON file")


COMMANDS = {"enqueue": cmd_enqueue}
