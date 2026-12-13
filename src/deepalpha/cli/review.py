"""CLI side of the continuous task: the review command, the injectable clock and the failure reasons.

Public: review_command, reason_suffix, now. The only clock of the CLI is ``now``; a test entry replaces ``utc_now``
here, production has no switch.
"""

import json
from pathlib import Path
import sys

from ..workflow import request_review
from ..workflow.review import utc_now
from ..workspace import load_ops

REASONS = ("cycle_count_unsupported", "previous_cycle_invalid", "cycle_input_budget", "cycle_transition_conflict",
           "submission_target_conflict", "handoff_too_large", "cycle_not_prepared", "review_source_invalid",
           "review_source_conflict", "review_pending", "review_not_continuous", "review_task_closed",
           "change_report_conflict", "task_stopped", "task_not_stopped", "source_material_required",
           "unsupported_task_format", "root_purpose_conflict")


def now():
    return utc_now()


def reason_suffix(args, exc) -> str:
    """Name the reason, task and cycle of a failure of the multi-cycle operations (stderr only)."""
    code = getattr(exc, "code", None)
    if code not in REASONS:
        return ""
    folder = args.data_dir / "tasks" / args.task_id
    ops = load_ops(folder) if folder.is_dir() else None
    return f" [reason={code} task={args.task_id} cycle={ops['current_cycle'] if ops else 1}]"


def review_command(args) -> int:
    try:
        result = request_review(args.data_dir, args.task_id, args.file, clock=now)
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}{reason_suffix(args, exc)}", file=sys.stderr)
        return 1
    print(json.dumps(result))
    return 0


def add_review_parser(commands) -> None:
    review = commands.add_parser("review")
    review.add_argument("task_id")
    review.add_argument("--file", type=Path)
