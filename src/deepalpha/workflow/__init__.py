"""Create and query tasks through workspace without depending on the CLI."""

from collections.abc import Sequence
import os
from pathlib import Path
from uuid import uuid4

from ..gleaner import GleanerError, SubmissionError
from ..workspace import ReviewError, InvalidTaskId, InvalidTaskRecord, load_ops, load_task, save_task, task_directory

from . import tree
from .cycle import cycle_phase, evidence_reachable
from .acquire import verify_fetch
from .advance import AdvanceError, advance_tree, show_tree
from .collect import collect_task
from .events import list_events
from .report import close_cycle
from .review import open_review_cycle, periodic_review, request_review
from .multi_cycle import run_continuous, run_counted
from .run import RunError, run_cycle, run_cycle_at
from .sources_check import check_catalog
from .dispatch import dispatch
from .stop import STOPPED, drain_task, stop_task, stopped_result
from .submit import submit_task

__all__ = [
    "dispatch", "stop_task", "drain_task", "task_events",
    "AdvanceError", "request_review", "periodic_review", "open_review_cycle",     "RunError", "verify_fetch", "check_catalog", "run_cycle", "run_cycle_at", "run_counted", "run_continuous", "run_task", "close_cycle", "cycle_phase", "evidence_reachable", "advance_tree", "show_tree", "tree", "EFFORTS", "FORMATS", "PRIORITIES", "InvalidRequest", "InvalidTaskId",
    "InvalidTaskRecord", "GleanerError", "SubmissionError", "collect_task", "create_task", "show_task", "submit_task",
]

EFFORTS = ("overview", "standard", "detailed")
FORMATS = ("report", "list", "ranking")
PRIORITIES = ("low", "normal", "high")


class InvalidRequest(ValueError):
    """A request argument has an invalid value."""


def _schedule(repeat: str, watch_file: Path | None = None, review_hours: int | None = None) -> dict:
    if repeat != "continuous" and (watch_file is not None or review_hours is not None):
        raise InvalidRequest("A watch file and review hours belong to a continuous task.")
    if repeat == "continuous":
        schedule = {"mode": repeat, "max_cycles": None}
        if watch_file is not None:
            schedule["watch_file"] = str(_watch_path(watch_file))
        if review_hours is not None:
            if type(review_hours) is not int or not 1 <= review_hours <= 8760:
                raise InvalidRequest("Review hours must be an integer from 1 to 8760.")
            schedule["review_hours"] = review_hours
        return schedule
    if repeat == "once":
        return {"mode": repeat, "max_cycles": None}
    if repeat.isascii() and repeat.isdecimal():
        try:
            limit = int(repeat)
        except ValueError as exc:
            raise InvalidRequest("Repeat count is too large.") from exc
        if limit >= 2:
            return {"mode": "count", "max_cycles": limit}
    raise InvalidRequest("Repeat must be once, continuous, or an integer of at least 2.")


def _watch_path(path: Path) -> Path:
    path = Path(os.path.abspath(path))
    if not path.is_absolute() or path.is_symlink() or not path.is_file():
        raise InvalidRequest("The watch file must be an existing regular file (not a link).")
    return path


def create_task(
    data_dir: Path,
    request: str,
    *,
    effort: str = "standard",
    format: str = "report",
    priority: str = "normal",
    scope: str | None = None,
    repeat: str = "once",
    attachments: Sequence[Path] = (),
    watch_file: Path | None = None,
    review_hours: int | None = None,
) -> str:
    if not request.strip():
        raise InvalidRequest("Request must contain non-whitespace text.")
    if effort not in EFFORTS or format not in FORMATS or priority not in PRIORITIES:
        raise InvalidRequest("Invalid effort, format, or priority.")
    schedule = _schedule(repeat, watch_file, review_hours)
    task_id = str(uuid4())
    record = {
        "request": request, "status": "created",
        "effort": effort, "format": format, "priority": priority, "scope": scope,
    }
    save_task(
        data_dir, task_id, record, attachments=attachments, schedule=schedule,
        cycle_state={"cycle": 1, "slices": []},
    )
    return task_id


def run_task(data_dir: Path, task_id: str, *, clock=None, **options) -> dict:
    """Run a one-time task as a single cycle, a counted task cycle by cycle and a continuous task one cycle per call.

    ``clock`` (a callable returning an aware datetime) is used by a continuous task only.
    """
    mode = load_task(data_dir, task_id).get("schedule", {}).get("mode")
    directory = task_directory(data_dir, task_id)
    halted = stopped_result(directory, task_id)
    if halted is not None:
        return halted  # a stop record comes first: no new submission, no judgment
    try:
        if mode == "continuous":
            return run_continuous(data_dir, task_id, **options, **({} if clock is None else {"clock": clock}))
        if mode == "count":
            return run_counted(data_dir, task_id, **options)
        return run_cycle(data_dir, task_id, **options)
    except (SubmissionError, ReviewError) as exc:  # a stop that arrived while this run was going
        halted = stopped_result(directory, task_id)
        if getattr(exc, "code", None) != STOPPED or halted is None:
            raise
        return halted


def show_task(data_dir: Path, task_id: str) -> dict[str, object]:
    record = load_task(data_dir, task_id)
    if "cycle" not in record:
        record.update(
            effort="standard", format="report", priority="normal", scope=None,
            attachments=[], schedule=_schedule("once"), cycle=None,
        )
    ops = load_ops(task_directory(data_dir, task_id))
    if ops is not None:  # a managed task adds its operating state; one-cycle tasks have no ops.json
        report = None if ops["last_closed_cycle"] is None else f"cycles/{ops['last_closed_cycle']}/report.md"
        changes = None if report is None else f"cycles/{ops['last_closed_cycle']}/changes.md"
        record.update(cycle=ops["current_cycle"], ops_status=ops["status"], reason=ops["reason"],
                      latest_report=report,
                      latest_changes=changes if changes and (task_directory(data_dir, task_id) / changes).is_file() else None,
                      next_review_at=ops["next_review_at"],
                      pending_source=ops["pending_source"] is not None)
    return record


def task_events(data_dir: Path, task_id: str) -> list[dict]:
    """Return the notifications of a task in order, writing the ones its records imply and that are missing."""
    load_task(data_dir, task_id)
    return list_events(task_directory(data_dir, task_id), task_id)
