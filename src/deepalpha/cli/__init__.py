"""Parse CLI arguments and report task results through the workflow API."""

import argparse
import json
from pathlib import Path
import sys

from ..workflow import (
    EFFORTS, FORMATS, PRIORITIES, InvalidRequest, InvalidTaskId,
    InvalidTaskRecord, create_task, show_task,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m deepalpha")
    parser.add_argument("--data-dir", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create")
    create.add_argument("request")
    create.add_argument("--effort", choices=EFFORTS, default="standard")
    create.add_argument("--format", choices=FORMATS, default="report")
    create.add_argument("--priority", choices=PRIORITIES, default="normal")
    create.add_argument("--scope")
    create.add_argument("--repeat", default="once")
    create.add_argument("--attach", action="append", type=Path, default=[])
    commands.add_parser("show").add_argument("task_id")
    args = parser.parse_args(argv)

    try:
        if args.command == "create":
            task_id = create_task(
                args.data_dir, args.request, effort=args.effort, format=args.format,
                priority=args.priority, scope=args.scope, repeat=args.repeat,
                attachments=args.attach,
            )
            print(task_id)
        else:
            print(json.dumps(show_task(args.data_dir, args.task_id)))
    except (InvalidRequest, InvalidTaskId) as exc:
        parser.error(str(exc))
    except (OSError, UnicodeError, InvalidTaskRecord) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0
