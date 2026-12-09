"""`scheduler migrate-policy`: idle migration to the configured policy.
Public: add_parser, cmd_migrate_policy. May import every package; no other package imports ops.
"""

from __future__ import annotations

import argparse
from typing import Callable


from ..revisions import PolicyRefused, migrate_policy
from .env import Env
from .output import EXIT_REFUSED, CliError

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


def add_parser(add: Callable[[str, str], argparse.ArgumentParser]) -> None:
    p = add("migrate-policy", "idle migration to the configured policy (scope, window mapping, timezone changes)")
    p.add_argument("--reason", required=True)
    p.add_argument("--actor", default="operator")


COMMANDS = {"migrate-policy": cmd_migrate_policy}
