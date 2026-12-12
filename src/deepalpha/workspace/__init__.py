"""Save and load task records on disk without depending on the workflow or CLI."""

from collections.abc import Sequence
import json
from pathlib import Path
import shutil
import stat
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


def _write_json(path: Path, record: dict[str, object]) -> None:
    with path.open("x", encoding="utf-8") as file:
        json.dump(record, file, ensure_ascii=False)
        file.write("\n")


def _copy_attachments(directory: Path, sources: Sequence[Path]) -> list[dict[str, str]]:
    attachments = []
    for number, source in enumerate(sources, start=1):
        if not stat.S_ISREG(source.stat().st_mode):
            raise OSError(f"Attachment is not a regular file: {source}")
        path = Path("attachments") / str(number) / source.name
        destination = directory / path
        destination.parent.mkdir(parents=True)
        shutil.copyfile(source, destination)
        attachments.append({"name": source.name, "path": path.as_posix()})
    return attachments


def save_task(
    data_dir: Path,
    task_id: str,
    record: dict[str, object],
    *,
    attachments: Sequence[Path],
    schedule: dict[str, object],
    cycle_state: dict[str, object],
) -> None:
    directory = _task_directory(data_dir, task_id)
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.mkdir()
    pending = directory / ".task.json.tmp"
    try:
        references = _copy_attachments(directory, attachments)
        _write_json(directory / "schedule.json", schedule)
        cycle = cycle_state["cycle"]
        state_path = directory / "cycles" / str(cycle) / "state.json"
        state_path.parent.mkdir(parents=True)
        _write_json(state_path, cycle_state)
        _write_json(pending, {**record, "task_id": task_id, "attachments": references})
        pending.replace(directory / "task.json")
    except (OSError, UnicodeError):
        shutil.rmtree(directory, ignore_errors=True)
        raise


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise InvalidTaskRecord(f"Invalid task data: {path.name}.") from exc


def load_task(data_dir: Path, task_id: str) -> dict[str, object]:
    directory = _task_directory(data_dir, task_id)
    record = _read_json(directory / "task.json")
    if (
        not isinstance(record, dict)
        or record.get("task_id") != task_id
        or not isinstance(record.get("request"), str)
        or not record["request"].strip()
        or record.get("status") != "created"
    ):
        raise InvalidTaskRecord("Invalid task record.")
    if set(record) == {"task_id", "request", "status"}:
        return record
    if not {"effort", "format", "priority", "scope", "attachments"} <= record.keys():
        raise InvalidTaskRecord("Incomplete task record.")
    schedule = _read_json(directory / "schedule.json")
    cycle_state = _read_json(directory / "cycles" / "1" / "state.json")
    if not isinstance(schedule, dict) or not isinstance(cycle_state, dict):
        raise InvalidTaskRecord("Invalid schedule or cycle state.")
    if cycle_state.get("cycle") != 1 or not isinstance(cycle_state.get("slices"), list):
        raise InvalidTaskRecord("Invalid cycle state.")
    return {**record, "schedule": schedule, "cycle": 1}
