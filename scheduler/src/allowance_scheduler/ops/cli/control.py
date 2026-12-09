"""`scheduler pause | resume | cancel`: operator controls persisted in the store.
Public: add_parser, cmd_pause, cmd_resume, cmd_cancel. May import every package; no other package imports ops.
"""

from __future__ import annotations

import argparse
from typing import Callable


from ...core.taskqueue import TaskQueue
from .env import Env
from .output import EXIT_USAGE, CliError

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


def add_parser(add: Callable[[str, str], argparse.ArgumentParser]) -> None:
    for name in ("pause", "resume"):
        p = add(name, f"{name} admissions (persisted, wakes the worker)")
        p.add_argument("--reason")
        p.add_argument("--actor", default="operator")
    p = add("cancel", "cancel a task (terminalize waiting work or request interruption of an active turn)")
    p.add_argument("task_id")
    p.add_argument("--reason")
    p.add_argument("--actor", default="operator")


COMMANDS = {"pause": cmd_pause, "resume": cmd_resume, "cancel": cmd_cancel}
