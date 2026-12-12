"""Save and load task records on disk without depending on the workflow or CLI."""

import json
from pathlib import Path
from uuid import UUID


class InvalidTaskId(ValueError):
    """The task ID is not in canonical UUID v4 form."""


class InvalidTaskRecord(ValueError):
    """The stored task record is malformed."""


def _task_directory(data_dir: Path, task_id: str) -> Path:
    try:
        parsed_id = UUID(task_id)
    except ValueError as exc:
        raise InvalidTaskId("Task ID must be a canonical UUID v4.") from exc
    if parsed_id.version != 4 or str(parsed_id) != task_id:
        raise InvalidTaskId("Task ID must be a canonical UUID v4.")
    return data_dir / "tasks" / task_id


def save_task(data_dir: Path, record: dict[str, str]) -> None:
    directory = _task_directory(data_dir, record["task_id"])
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir()
    pending = directory / ".task.json.tmp"
    try:
        with pending.open("x", encoding="utf-8") as file:
            json.dump(record, file, ensure_ascii=False)
            file.write("\n")
        pending.replace(directory / "task.json")
    except (OSError, UnicodeError):
        try:
            pending.unlink(missing_ok=True)
            directory.rmdir()
        except OSError:
            # Cleanup is best effort. An unpublished record cannot be loaded.
            pass
        raise


def load_task(data_dir: Path, task_id: str) -> dict[str, str]:
    path = _task_directory(data_dir, task_id) / "task.json"
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise InvalidTaskRecord("Invalid task record.") from exc
    if (
        not isinstance(record, dict)
        or record.get("task_id") != task_id
        or not isinstance(record.get("request"), str)
        or not record["request"].strip()
        or record.get("status") != "created"
    ):
        raise InvalidTaskRecord("Invalid task record.")
    return record
