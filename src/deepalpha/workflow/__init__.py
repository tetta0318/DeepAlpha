"""Create and query tasks through workspace without depending on the CLI."""

from pathlib import Path
from uuid import uuid4

from ..workspace import InvalidTaskId, InvalidTaskRecord, load_task, save_task

__all__ = ["InvalidRequest", "InvalidTaskId", "InvalidTaskRecord", "create_task", "show_task"]


class InvalidRequest(ValueError):
    """The request does not contain a task description."""


def create_task(data_dir: Path, request: str) -> str:
    if not request.strip():
        raise InvalidRequest("Request must contain non-whitespace text.")
    task_id = str(uuid4())
    save_task(data_dir, {"task_id": task_id, "request": request, "status": "created"})
    return task_id


def show_task(data_dir: Path, task_id: str) -> dict[str, str]:
    return load_task(data_dir, task_id)
