"""Parse CLI arguments and report task results through the workflow API."""

import argparse
import json
from pathlib import Path
import sys

from ..workflow import InvalidRequest, InvalidTaskId, InvalidTaskRecord, create_task, show_task


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m deepalpha")
    parser.add_argument("--data-dir", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("create").add_argument("request")
    commands.add_parser("show").add_argument("task_id")
    args = parser.parse_args(argv)

    try:
        if args.command == "create":
            print(create_task(args.data_dir, args.request))
        else:
            print(json.dumps(show_task(args.data_dir, args.task_id)))
    except (InvalidRequest, InvalidTaskId) as exc:
        parser.error(str(exc))
    except (OSError, UnicodeError, InvalidTaskRecord) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0
