"""Create and query tasks through workspace without depending on the CLI."""

from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

from ..gleaner import GleanerError, SubmissionError
from ..workspace import InvalidTaskId, InvalidTaskRecord, load_task, save_task

from . import tree
from .cycle import cycle_phase, evidence_reachable
from .acquire import verify_fetch
from .advance import AdvanceError, advance_tree, show_tree
from .collect import collect_task
from .report import close_cycle
from .run import RunError, run_cycle, run_cycle_at
from .sources_check import check_catalog
from .submit import submit_task

__all__ = [
    "AdvanceError",     "RunError", "verify_fetch", "check_catalog", "run_cycle", "run_cycle_at", "close_cycle", "cycle_phase", "evidence_reachable", "advance_tree", "show_tree", "tree", "EFFORTS", "FORMATS", "PRIORITIES", "InvalidRequest", "InvalidTaskId",
    "InvalidTaskRecord", "GleanerError", "SubmissionError", "collect_task", "create_task", "show_task", "submit_task",
]

EFFORTS = ("overview", "standard", "detailed")
FORMATS = ("report", "list", "ranking")
PRIORITIES = ("low", "normal", "high")


class InvalidRequest(ValueError):
    """A request argument has an invalid value."""


def _schedule(repeat: str) -> dict[str, str | int | None]:
    if repeat in ("once", "continuous"):
        return {"mode": repeat, "max_cycles": None}
    if repeat.isascii() and repeat.isdecimal():
        try:
            limit = int(repeat)
        except ValueError as exc:
            raise InvalidRequest("Repeat count is too large.") from exc
        if limit >= 2:
            return {"mode": "count", "max_cycles": limit}
    raise InvalidRequest("Repeat must be once, continuous, or an integer of at least 2.")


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
) -> str:
    if not request.strip():
        raise InvalidRequest("Request must contain non-whitespace text.")
    if effort not in EFFORTS or format not in FORMATS or priority not in PRIORITIES:
        raise InvalidRequest("Invalid effort, format, or priority.")
    schedule = _schedule(repeat)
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


def show_task(data_dir: Path, task_id: str) -> dict[str, object]:
    record = load_task(data_dir, task_id)
    if "cycle" not in record:
        record.update(
            effort="standard", format="report", priority="normal", scope=None,
            attachments=[], schedule=_schedule("once"), cycle=None,
        )
    return record
