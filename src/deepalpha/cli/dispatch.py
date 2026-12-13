"""The dispatch command: one JSON summary of the opportunities spent. Exit 1 when a permanent error is listed."""

import argparse
import json
from pathlib import Path
import sys

from ..workflow import dispatch
from .review import now


def _turns(text: str) -> int:
    if not (text.isascii() and text.isdigit() and int(text) >= 1):
        raise argparse.ArgumentTypeError("--turns must be a positive integer")
    return int(text)


def add_dispatch_parser(commands) -> None:
    parser = commands.add_parser("dispatch")
    parser.add_argument("--gleaner-config", required=True, type=Path)
    parser.add_argument("--project-id", required=True)
    parser.add_argument("--gleaner-command", default="gleaner")
    parser.add_argument("--turns", type=_turns, default=1)
    parser.add_argument("--sources", type=Path)


def dispatch_command(args) -> int:
    try:
        sources = args.sources.read_bytes() if args.sources else None
        result = dispatch(args.data_dir, config=args.gleaner_config, project_id=args.project_id,
                          command=args.gleaner_command, turns=args.turns, catalog=sources, clock=now)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    for item in result["errors"]:
        print(f"Error: {item['reason']} task={item['task_id']} cycle={item['cycle']}: {item['message']}", file=sys.stderr)
    return 1 if any(not item["transient"] for item in result["errors"]) else 0
