"""Per-cycle task input and output: registration, collection, slice files, catalog and input references.

Public: InitialSubmission (one cycle of one task), lock_submission. The package ``__init__`` is the
import point; this module depends only on atomic, errors, fetch and tree.
"""

from collections.abc import Iterator
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
from uuid import UUID

from ..failpoint import failpoint
from .atomic import replace_bytes as _replace_bytes, replace_text as _replace_text
from .errors import InvalidTaskRecord, check_cycle
from .fetch import FetchFiles
from .tree import lock_tree, save_state


def read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise InvalidTaskRecord(f"Invalid task data: {path.name}.") from exc


_read_json = read_json


def replace_json(path: Path, record: dict[str, object]) -> None:
    _replace_text(path, json.dumps(record, ensure_ascii=False) + "\n")


_replace_json = replace_json


_SLICE_FILES = {"spec.json", "brief.md", "decision.json", "decision.md", "next.json", "rejection.json",
                "submission.json", "collection.json", "result.md",
                "handoff.md", "review-source.md"}


class InitialSubmission(FetchFiles):
    """Store the durable registration and cycle state under one task lock."""

    def __init__(self, directory: Path, slice_id: str | None = None, cycle: int = 1) -> None:
        self.slice_id = slice_id
        self.directory = directory
        self.cycle_number = check_cycle(cycle)
        self.cycle = directory / "cycles" / str(cycle)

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
        path = base / "cycles" / str(self.cycle_number) / "slices" / slice_id / name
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
        number = str(self.cycle_number)
        if len(parts) == 5 and parts[:3] == ["cycles", number, "slices"]:
            return self.slice_file(parts[3], parts[4])
        if len(parts) == 5 and parts[:3] == ["cycles", number, "fetches"] and parts[4] == "result.md":
            return self.fetch_file(parts[3], "result.md")
        raise InvalidTaskRecord("Invalid task input reference.")

    def _record_path(self, name: str) -> Path:
        if self.slice_id is None:
            return self.cycle / name
        return self.slice_file(self.slice_id, name)

    def cycle_state(self) -> dict:
        state = _read_json(self.cycle / "state.json")
        if (not isinstance(state, dict) or not isinstance(state.get("slices"), list)
                or state.get("cycle") != self.cycle_number):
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
def lock_submission(directory: Path, cycle: int = 1) -> Iterator[InitialSubmission]:
    submission = InitialSubmission(directory, cycle=cycle)
    with (submission.cycle / ".submit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield submission


def open_cycle_state(directory: Path, cycle: int) -> None:
    """Create cycles/<n>/state.json as ``{cycle: n, slices: []}`` unless it exists (idempotent)."""
    with lock_tree(directory, cycle):
        path = directory / "cycles" / str(cycle) / "state.json"
        if not path.exists():
            replace_json(path, {"cycle": cycle, "slices": []})
