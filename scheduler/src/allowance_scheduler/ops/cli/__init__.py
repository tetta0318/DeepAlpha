"""The `scheduler` command line (docs/04-operations.md, OPERATIONS.md): parser assembly and `main`.

    scheduler [--config PATH] [--json] <command> ...

Commands: enqueue, status, run (--dry-run | --once | loop), pause, resume, cancel, reconcile,
migrate-policy, estimates (report | replay | mark-concurrent), live (plan | identity | run),
probe (schema | read). One module per command; this package depends on `ops.wiring` for all construction.

Output: with `--json` every command prints exactly one JSON object (`run` prints one object per
line: events, then a final `summary`). Every object has `schema`, `command`, `ok` and `simulation`.
Errors are `{"ok": false, "error": {"code", "message"}}` on stdout in JSON mode, on stderr otherwise.
`live` and `probe` print their own text and JSON as before and need no `--config` when
`live identity` or `probe --codex-command` is used.

Exit codes: 0 success; 1 operational failure; 2 invalid input, configuration or usage;
3 refused (live gate, policy guard, catalog guard); 4 conflict (worker lock held, state conflict).
"""

from __future__ import annotations

import argparse
import sys
from typing import Any, Callable, Sequence, TextIO

from ...core.lock import LockHeldError
from ...core.store import SchemaError
from ...sim.scenario import ScenarioError
from ..config import ConfigError, load_config
from ..estimates import CatalogError, CatalogRefused
from ..revisions import PolicyRefused
from . import control, enqueue, estimates, live, migrate, probe, reconcile, run, status
from .env import Env, add_common_flags
from .output import EXIT_CONFLICT, EXIT_FAIL, EXIT_OK, EXIT_REFUSED, EXIT_USAGE, CliError, Reporter

_MODULES = (enqueue, status, run, control, reconcile, migrate, estimates, live, probe)
COMMANDS: dict[str, Callable[[Env], int]] = {name: fn for m in _MODULES for name, fn in m.COMMANDS.items()}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="scheduler", description="Allowance scheduler (see OPERATIONS.md)")
    add_common_flags(parser, top=True)
    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help_)
        add_common_flags(p, top=False)
        return p

    for m in _MODULES:
        m.add_parser(add)
    return parser


def _command_label(args: argparse.Namespace) -> str:
    for attr in ("estimates_command", "live_command", "probe_command"):
        if getattr(args, attr, None):
            return f"{args.command} {getattr(args, attr)}"
    return args.command


def _config_optional(args: argparse.Namespace) -> bool:
    """`live identity` and `probe --codex-command ...` talk to Codex without an instance configuration."""
    if args.command == "live":
        return not live.needs_config(args)
    if args.command == "probe":
        return not probe.needs_config(args)
    return False


def main(argv: Sequence[str] | None = None, *, out: TextIO | None = None, err: TextIO | None = None,
         **kw: Any) -> int:
    """Entry point. Keyword-only extras are test seams: clock, transport_factory, version_fn, digest_fn,
    stop_event, install_signals, environ (the SCHED_* overrides; default: the process environment)."""
    out, err = out or sys.stdout, err or sys.stderr
    try:
        args = build_parser().parse_args(argv)
    except SystemExit as exc:  # argparse already printed usage to stderr
        return EXIT_USAGE if exc.code not in (0, None) else EXIT_OK
    as_json = bool(args.json)
    rep = Reporter(_command_label(args), as_json, False, out, err)
    cfg = None
    if args.config or not _config_optional(args):
        if not args.config:
            return rep.error("usage", "--config PATH is required", EXIT_USAGE)
        try:
            cfg = load_config(args.config, provider="fake" if args.fake_provider else None, environ=kw.get("environ"))
        except ConfigError as exc:
            return rep.error("invalid_config", str(exc), EXIT_USAGE)
        rep.simulation = cfg.simulation
    env = Env(args, cfg, rep, kw)  # type: ignore[arg-type]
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


__all__ = ["COMMANDS", "CliError", "build_parser", "main"]
