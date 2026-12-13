"""Parse CLI arguments and report task results through the workflow API."""

import argparse
import json
from pathlib import Path
import sys

from ..failpoint import validate
from ..workflow import (
    EFFORTS, FORMATS, check_catalog, PRIORITIES, InvalidRequest, InvalidTaskId,
    GleanerError, advance_tree, run_cycle, show_tree, collect_task, create_task, show_task, submit_task,
)


def _run(args) -> int:
    try:
        sources = args.sources.read_bytes() if args.sources else None
        result = run_cycle(
            args.data_dir, args.task_id, config=args.gleaner_config, project_id=args.project_id,
            command=args.gleaner_command, max_steps=args.max_steps, poll_seconds=args.poll_seconds,
            catalog=sources,
        )
    except (OSError, ValueError, GleanerError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    for item in result.get("attention", ()):
        why = item.get("recovery_reason") or item.get("reasons")
        why = ",".join(why) if isinstance(why, list) else why
        details = ", ".join(
            f"{label} {item[key]}" for label, key in (("attempt", "attempt_id"), ("slice", "slice_id")) if item.get(key))
        line = " ".join(part for part in (item["category"], why) if part)
        print(f"Attention: {line}" + (f" ({details})" if details else ""), file=sys.stderr)
    return 0 if result["status"] == "closed" else 2


def _check_sources(args) -> int:
    try:
        results = check_catalog(args.sources.read_bytes(), args.url)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(results, ensure_ascii=False))
    return 0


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
    submit = commands.add_parser("submit")
    submit.add_argument("task_id")
    submit.add_argument("--gleaner-config", required=True, type=Path)
    submit.add_argument("--kind", choices=("research", "thought"), default="research")
    submit.add_argument("--project-id", required=True)
    submit.add_argument("--gleaner-command", default="gleaner")
    run = commands.add_parser("run")
    run.add_argument("task_id")
    run.add_argument("--gleaner-config", type=Path)
    run.add_argument("--project-id")
    run.add_argument("--sources", type=Path)
    run.add_argument("--gleaner-command", default="gleaner")
    run.add_argument("--max-steps", type=int, default=120)
    run.add_argument("--poll-seconds", type=float, default=5.0)
    check = commands.add_parser("check-sources")
    check.add_argument("--sources", required=True, type=Path)
    check.add_argument("--url", action="append", default=[])
    commands.add_parser("tree").add_argument("task_id")
    for name in ("advance", "collect"):
        subparser = commands.add_parser(name)
        subparser.add_argument("task_id")
        subparser.add_argument("--gleaner-command", default="gleaner")
    args = parser.parse_args(argv)
    try:
        validate()
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if args.command == "run":
        return _run(args)
    if args.command == "check-sources":
        return _check_sources(args)
    try:
        if args.command == "create":
            task_id = create_task(
                args.data_dir, args.request, effort=args.effort, format=args.format,
                priority=args.priority, scope=args.scope, repeat=args.repeat,
                attachments=args.attach,
            )
            print(task_id)
        elif args.command == "show":
            print(json.dumps(show_task(args.data_dir, args.task_id)))
        elif args.command == "submit":
            response = submit_task(
                args.data_dir, args.task_id, config=args.gleaner_config,
                project_id=args.project_id, command=args.gleaner_command, kind=args.kind,
            )
            print(json.dumps(response))
        elif args.command == "tree":
            print(json.dumps(show_tree(args.data_dir, args.task_id)))
        else:
            action = advance_tree if args.command == "advance" else collect_task
            print(json.dumps(action(args.data_dir, args.task_id, command=args.gleaner_command)))
    except (InvalidRequest, InvalidTaskId) as exc:
        parser.error(str(exc))
    except (OSError, ValueError, GleanerError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
    return 0
