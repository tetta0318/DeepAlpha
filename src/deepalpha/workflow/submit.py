"""Prepare immutable slice inputs and register or replay their Gleaner payloads."""

from pathlib import Path
from uuid import UUID, uuid4

from ..failpoint import failpoint
from ..gleaner import (
    SubmissionError, build_document_submission, enqueue_document, file_digest,
    stage_source, submission_target, validate_source_path,
)
from ..research import render_brief, root_research_spec, thought_goal
from ..workspace import (
    InvalidTaskRecord, is_stopped, load_task, lock_initial_submission, mark_attempt, open_cycle_state,
    task_directory,
)
from .catalog import load_catalog
from .cycle import require_prepared, reserve_purpose, thought_root_spec
from .tree import input_sha256


def _slice_id(saved: dict[str, object] | None) -> str:
    if saved is None:
        return str(uuid4())
    value = saved.get("slice_id")
    if isinstance(value, str):
        try:
            parsed = UUID(value)
        except ValueError:
            pass
        else:
            if parsed.version == 4 and str(parsed) == value:
                return value
    raise InvalidTaskRecord("Invalid saved root slice ID.")


def _valid_uuid4(value: object) -> bool:
    try:
        return isinstance(value, str) and str(UUID(value, version=4)) == value
    except ValueError:
        return False


def _new_slice_id(task_id: str, cycle: int, root_slice_id: str | None, purpose: str | None) -> str:
    """Cycle 1 keeps the task ID as a reserved root; later cycles need the caller's UUID v4."""
    if cycle == 1:
        if root_slice_id is not None and root_slice_id != task_id:
            raise SubmissionError("Cycle 1 root slice ID is the task ID.")
        return task_id if purpose == "single_cycle" else str(uuid4())
    if not _valid_uuid4(root_slice_id):
        raise SubmissionError("A cycle after the first needs a root slice ID in UUID v4 form.")
    return root_slice_id


def submit_task(
    data_dir: Path, task_id: str, *, config: Path, project_id: str, command: str = "gleaner",
    kind: str = "research", purpose: str | None = None, catalog: bytes | None = None,
    cycle: int = 1, root_slice_id: str | None = None, register: bool = True,
) -> dict[str, object]:
    """Prepare the root and, unless ``register`` is false, enqueue it; a stopped task refuses (task_stopped)."""
    task = load_task(data_dir, task_id)
    if is_stopped(task_directory(data_dir, task_id)):
        raise SubmissionError("The task is stopped.", code="task_stopped")
    attachments = task.get("attachments")
    if kind not in ("thought", "research"):
        raise SubmissionError("Unknown root slice kind.")
    if not isinstance(attachments, list) or (kind == "research" and not attachments):
        raise SubmissionError("The task needs at least one saved attachment to submit.")
    config_path, config_digest, root = submission_target(config)
    target = {
        "gleaner_config": str(config_path),
        "gleaner_config_sha256": config_digest,
        "source_root": str(root),
    }

    if cycle > 1 and not _valid_uuid4(root_slice_id):
        raise SubmissionError("A cycle after the first needs a root slice ID in UUID v4 form.")
    require_prepared(task_directory(data_dir, task_id), task, cycle, root_slice_id)
    if cycle > 1:
        open_cycle_state(task_directory(data_dir, task_id), cycle)
    with lock_initial_submission(data_dir, task_id, cycle) as workspace:
        saved = workspace.load()
        if saved is not None and saved.get("kind", "research") != kind:
            raise SubmissionError("Saved root slice kind has changed.")
        if saved is not None and any(saved.get(key) != value for key, value in target.items()):
            raise SubmissionError("Gleaner submission target has changed.")
        # A reservation can survive a crash before submission.json is written.
        slice_id = _new_slice_id(task_id, cycle, root_slice_id, purpose) if saved is None else _slice_id(saved)
        if cycle > 1 and root_slice_id not in (None, slice_id):
            raise SubmissionError("Saved root slice ID differs from the requested one.")
        for item in attachments:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise InvalidTaskRecord("Invalid saved attachment.")
            validate_source_path(item.get("path"))
            workspace.attachment(item["path"])
        reserve_purpose(workspace, task, saved, kind, purpose, catalog)
        failpoint("submit.reserved")
        frozen = None
        if kind == "thought":
            state = workspace.cycle_state()
            frozen = load_catalog(workspace.directory, state)
            spec = thought_root_spec(task, slice_id, state)
        else:
            spec = root_research_spec(task_id=task_id, slice_id=slice_id, question=task["request"],
                                      attachments=attachments, cycle=cycle)
        record, metrics = prepare_submission(workspace, task, spec, target, project_id, catalog=frozen)
        known_id = saved.get("gleaner_task_id") if saved else None
        record["gleaner_task_id"] = known_id
        if saved is not None:
            # Records from 2A/3A predate byte counts.
            upgraded = {key: record[key] for key in ("source_bytes", "input_bytes")}
            if {**upgraded, **saved} != record:
                raise SubmissionError("Saved submission contents have changed.")
        workspace.save(record, metrics)
        failpoint("submit.prepared")
        if not register:
            return {"task_id": task_id, "cycle": cycle, "slice_id": slice_id,
                    "idempotency_key": record["idempotency_key"], "gleaner_task_id": known_id, "duplicate": False,
                    **({"kind": kind} if kind == "thought" else {})}
        if is_stopped(workspace.directory):  # checked again under the cycle lock, right before the call
            raise SubmissionError("The task is stopped.", code="task_stopped")
        if purpose == "single_cycle":
            mark_attempt(workspace.directory, cycle, record["idempotency_key"])
        gleaner_task_id, duplicate = register_submission(record, command)
        failpoint("submit.enqueued")
        workspace.save({**record, "gleaner_task_id": gleaner_task_id}, metrics)
        failpoint("submit.recorded")
        key = record["idempotency_key"]

    return {
        "task_id": task_id,
        "cycle": cycle,
        "slice_id": slice_id,
        "idempotency_key": key,
        "gleaner_task_id": gleaner_task_id,
        "duplicate": duplicate,
        **({"kind": kind} if kind == "thought" else {}),
    }


def prepare_submission(workspace, task, spec, target, project_id, *, source_slice_id=None, catalog=None):
    """Freeze a slice's spec, sources and registration payload before enqueue."""
    task_id, slice_id = spec["task_id"], spec["slice_id"]
    kind = spec["kind"]
    source_id = source_slice_id or slice_id
    root = Path(target["source_root"])
    cycle = workspace.cycle_number
    paths = {i["path"]: f"deepalpha/{task_id}/{cycle}/{source_id}/{i['path']}" for i in spec["inputs"]}
    workspace.write_slice_file(slice_id, "spec.json", spec, immutable=True)
    question = spec["question"]
    options = {}
    if kind == "thought":
        acquisition = workspace.cycle_state().get("single_cycle", {}).get("acquisition") or {}
        brief = render_brief(spec, request=task["request"], conditions=task, paths=paths, catalog=catalog,
                             reference_time=acquisition.get("started_at"))
        workspace.write_slice_file(slice_id, "brief.md", brief, immutable=True)
        question = thought_goal(spec, paths[spec["inputs"][0]["path"]])
        options["slices"] = ["whole-section"]
    elif spec["parent_slice_id"]:
        parts = [question, *spec["completion"]]
        # All three fields together can occupy the entire 2000-character goal.
        separator = "\n" if sum(map(len, parts)) + len(parts) - 1 <= 2000 else ""
        question = separator.join(parts)

    digests, sizes = {}, {}
    for relative, path in paths.items():
        source = workspace.input_file(relative)
        try:
            digests[path] = file_digest(source)
            stage_source(root, path, source, digests[path])
            sizes[path] = (root / path).stat().st_size
        except OSError as exc:
            raise SubmissionError(f"Source is not readable: {path}", code="source_unreadable") from exc
    submission = build_document_submission(
        project_id=project_id, task_id=task_id, cycle=cycle, slice_id=slice_id,
        question=question, source_root=root, sources=list(paths.values()),
        required_fields=spec["outputs"], **options,
    )
    total = sum(sizes.values())
    record = {
        **target, "slice_id": slice_id, "idempotency_key": submission["idempotency_key"],
        "submission": submission, "source_sha256": digests, "source_bytes": sizes,
        "input_bytes": total, "gleaner_task_id": None,
    }
    if kind == "thought":
        record["kind"] = kind
    if source_slice_id:
        record["source_slice_id"] = source_slice_id
    metrics = {"input_bytes": total, "input_sha256": input_sha256(
        spec["inputs"], {p: digests[v] for p, v in paths.items()})}
    return record, metrics


def register_submission(record, command):
    """Replay the frozen payload and reconcile an already confirmed external ID."""
    source_root = Path(record["source_root"])
    for path, expected in record["source_sha256"].items():
        source = source_root / path
        try:
            changed = source.resolve() != source or file_digest(source) != expected
        except (OSError, SubmissionError):
            changed = True
        if changed:
            raise SubmissionError(f"Staged source has changed: {path}", code="staged_source_changed")
    task_id, duplicate = enqueue_document(command, Path(record["gleaner_config"]),
                                          record["gleaner_config_sha256"], record["submission"])
    if record["gleaner_task_id"] not in (None, task_id):
        raise SubmissionError("Gleaner task ID differs from the saved task ID.", code="task_id_mismatch")
    return task_id, duplicate
