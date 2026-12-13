"""The stop and drain commands (design 7C): print the stop record or the late-arrival query as JSON."""

import json
from pathlib import Path
import sys

from ..workflow import GleanerError, drain_task, stop_task
from .review import now, reason_suffix


def add_stop_parsers(commands) -> None:
    commands.add_parser("stop").add_argument("task_id")
    drain = commands.add_parser("drain")
    drain.add_argument("task_id")
    drain.add_argument("--gleaner-command", default="gleaner")


def stop_command(args) -> int:
    try:
        if args.command == "stop":
            result = stop_task(args.data_dir, args.task_id, clock=now)
        else:
            result = drain_task(args.data_dir, args.task_id, command=args.gleaner_command)
    except (OSError, ValueError, GleanerError) as exc:
        print(f"Error: {exc}{reason_suffix(args, exc)}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 1 if result.get("errors") else 0
