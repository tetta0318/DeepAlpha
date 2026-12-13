"""Save and load task records on disk without depending on the workflow or CLI."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
import shutil
import stat
from tempfile import NamedTemporaryFile
from uuid import UUID

from ..failpoint import failpoint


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


def _replace_text(path: Path, text: str) -> None:
    pending = NamedTemporaryFile(mode="w", dir=path.parent, encoding="utf-8", delete=False)
    temporary = Path(pending.name)
    try:
        with pending:
            pending.write(text)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _replace_bytes(path: Path, data: bytes) -> None:
    pending = NamedTemporaryFile(mode="wb", dir=path.parent, delete=False)
    temporary = Path(pending.name)
    try:
        with pending:
            pending.write(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _replace_json(path: Path, record: dict[str, object]) -> None:
    _replace_text(path, json.dumps(record, ensure_ascii=False) + "\n")


_SLICE_FILES = {"spec.json", "brief.md", "decision.json", "decision.md", "next.json", "rejection.json",
                "submission.json", "collection.json", "result.md"}


class InitialSubmission:
    """Store the durable registration and cycle state under one task lock."""

    def __init__(self, directory: Path, slice_id: str | None = None) -> None:
        self.slice_id = slice_id
        self.directory = directory
        self.cycle = directory / "cycles" / "1"

    def attachment(self, relative: str) -> Path:
        base = self.directory.resolve()
        path = base / relative
        if path.resolve() != path or not path.is_relative_to(base / "attachments"):
            raise InvalidTaskRecord("Attachment reference is outside the task attachments.")
        return path

    def slice_file(self, slice_id: str, name: str) -> Path:
        try:
            valid = isinstance(slice_id, str) and str(UUID(slice_id, version=4)) == slice_id
        except ValueError:
            valid = False
        if not valid or name not in _SLICE_FILES:
            raise InvalidTaskRecord("Invalid slice file reference.")
        base = self.directory.resolve()
        path = base / "cycles" / "1" / "slices" / slice_id / name
        if path.resolve() != path:
            raise InvalidTaskRecord("Invalid linked slice file reference.")
        return path

    def write_slice_file(self, slice_id: str, name: str, data: dict | str, *, immutable: bool) -> None:
        path = self.slice_file(slice_id, name)
        text = json.dumps(data, ensure_ascii=False) + "\n" if name.endswith(".json") else data
        if immutable and path.exists():
            if path.read_bytes() != text.encode("utf-8"):
                raise InvalidTaskRecord(f"Saved slice file has changed: {name}")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        _replace_text(path, text)

    def read_slice_file(self, slice_id: str, name: str) -> dict | str:
        path = self.slice_file(slice_id, name)
        if name.endswith(".json"):
            record = _read_json(path)
            if not isinstance(record, dict):
                raise InvalidTaskRecord(f"Invalid slice record: {name}")
            return record
        return path.read_bytes().decode("utf-8")

    def catalog_file(self) -> Path:
        """Return the task's frozen source catalog path, whether or not it exists."""
        return self.directory / "sources" / "catalog.json"

    def read_catalog(self) -> bytes | None:
        try:
            return self.catalog_file().read_bytes()
        except FileNotFoundError:
            return None

    def freeze_catalog(self, data: bytes) -> None:
        """Write the catalog bytes once; identical bytes are accepted, different ones refused."""
        existing = self.read_catalog()
        if existing is not None:
            if existing != data:
                raise InvalidTaskRecord("A different source catalog is already saved.")
            return
        path = self.catalog_file()
        path.parent.mkdir(parents=True, exist_ok=True)
        _replace_bytes(path, data)

    def input_file(self, relative: str) -> Path:
        parts = relative.split("/")
        if any(part in ("", ".", "..") for part in parts) or "\\" in relative or "\x00" in relative:
            raise InvalidTaskRecord("Invalid task input reference.")
        if parts[0] == "attachments" and len(parts) > 1:
            return self.attachment(relative)
        if len(parts) == 5 and parts[:3] == ["cycles", "1", "slices"]:
            return self.slice_file(parts[3], parts[4])
        raise InvalidTaskRecord("Invalid task input reference.")

    def _record_path(self, name: str) -> Path:
        if self.slice_id is None:
            return self.cycle / name
        return self.slice_file(self.slice_id, name)

    def cycle_state(self) -> dict:
        state = _read_json(self.cycle / "state.json")
        if not isinstance(state, dict) or not isinstance(state.get("slices"), list):
            raise InvalidTaskRecord("Invalid cycle state.")
        return state

    def load_collection(self) -> dict | None:
        try:
            record = _read_json(self._record_path("collection.json"))
        except FileNotFoundError:
            return None
        if not isinstance(record, dict):
            raise InvalidTaskRecord("Invalid collection record.")
        return record

    def load(self) -> dict[str, object] | None:
        try:
            record = _read_json(self._record_path("submission.json"))
        except FileNotFoundError:
            return None
        if not isinstance(record, dict):
            raise InvalidTaskRecord("Invalid Gleaner submission record.")
        return record

    def save_gleaner_status(self, record: dict[str, object]) -> None:
        _replace_json(self.cycle / "gleaner_status.json", record)

    def load_gleaner_status(self) -> dict | None:
        try:
            record = _read_json(self.cycle / "gleaner_status.json")
        except FileNotFoundError:
            return None
        if not isinstance(record, dict):
            raise InvalidTaskRecord("Invalid Gleaner status record.")
        return record

    def save_collection(self, record: dict[str, object]) -> None:
        _replace_json(self._record_path("collection.json"), record)

    def save(self, record: dict, metrics: dict | None = None) -> None:
        _replace_json(self._record_path("submission.json"), record)
        failpoint("workspace.submission_saved")
        state = self.cycle_state()
        entry = next((s for s in state["slices"] if s["slice_id"] == record["slice_id"]), None)
        if entry is None:
            entry = {"slice_id": record["slice_id"]}
            state["slices"].append(entry)
        entry.update(kind=record.get("kind", "research"), idempotency_key=record["idempotency_key"],
                     gleaner_task_id=record["gleaner_task_id"], **(metrics or {}))
        save_state(self.directory, state)


@contextmanager
def lock_initial_submission(data_dir: Path, task_id: str) -> Iterator[InitialSubmission]:
    directory = _task_directory(data_dir, task_id)
    submission = InitialSubmission(directory)
    with (submission.cycle / ".submit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield submission


from .report import ResultConflict, write_report
from .tree import (  # noqa: E402
    InvalidTreeRecord, load_state, lock_tree, regenerate_index, save_state, write_result,
)


def task_directory(data_dir: Path, task_id: str) -> Path:
    """Return the directory of a task after validating its ID, for the tree functions."""
    return _task_directory(data_dir, task_id)
