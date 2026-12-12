"""Submit the initial research slice and reconcile its Gleaner task ID."""

from pathlib import Path
from uuid import UUID, uuid4

from ..gleaner import (
    SubmissionError, build_document_submission, enqueue_document, file_digest,
    stage_source, submission_target, validate_source_path,
)
from ..workspace import InvalidTaskRecord, load_task, lock_initial_submission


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
    raise InvalidTaskRecord("Invalid saved research slice ID.")


def submit_task(
    data_dir: Path, task_id: str, *, config: Path, project_id: str, command: str = "gleaner"
) -> dict[str, object]:
    task = load_task(data_dir, task_id)
    attachments = task.get("attachments")
    if not isinstance(attachments, list) or not attachments:
        raise SubmissionError("The task needs at least one saved attachment to submit.")
    config_path, config_digest, root = submission_target(config)
    target = {
        "gleaner_config": str(config_path),
        "gleaner_config_sha256": config_digest,
        "source_root": str(root),
    }

    with lock_initial_submission(data_dir, task_id) as workspace:
        saved = workspace.load()
        if saved is not None and any(saved.get(key) != value for key, value in target.items()):
            raise SubmissionError("Gleaner submission target has changed.")
        slice_id = _slice_id(saved)
        paths = []
        sources = {}
        digests = {}
        for attachment in attachments:
            relative = attachment.get("path") if isinstance(attachment, dict) else None
            validate_source_path(relative)
            path = f"deepalpha/{task_id}/1/{slice_id}/{relative}"
            validate_source_path(path)
            source = workspace.attachment(relative)
            paths.append(path)
            sources[path] = source
            digests[path] = file_digest(source)
        if saved is not None and saved.get("source_sha256") != digests:
            raise SubmissionError("Saved submission sources have changed.")
        for path, source in sources.items():
            stage_source(root, path, source, digests[path])

        submission = build_document_submission(
            project_id=project_id, task_id=task_id, cycle=1, slice_id=slice_id,
            question=task["request"], source_root=root, sources=paths,
        )
        key = submission["idempotency_key"]
        known_id = saved.get("gleaner_task_id") if saved is not None else None
        record = {
            **target,
            "slice_id": slice_id,
            "idempotency_key": key,
            "submission": submission,
            "source_sha256": digests,
            "gleaner_task_id": known_id,
        }
        if saved is not None and saved != record:
            raise SubmissionError("Saved submission contents have changed.")
        workspace.save(record)
        gleaner_task_id, duplicate = enqueue_document(command, config_path, config_digest, submission)
        if known_id is not None and known_id != gleaner_task_id:
            raise SubmissionError("Gleaner task ID differs from the saved task ID.")
        workspace.save({**record, "gleaner_task_id": gleaner_task_id})

    return {
        "task_id": task_id,
        "cycle": 1,
        "slice_id": slice_id,
        "idempotency_key": key,
        "gleaner_task_id": gleaner_task_id,
        "duplicate": duplicate,
    }
