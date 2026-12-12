"""Submit the initial root slice and reconcile its Gleaner task ID."""

from pathlib import Path
from uuid import UUID, uuid4

from ..gleaner import (
    SubmissionError, build_document_submission, enqueue_document, file_digest,
    stage_source, submission_target, validate_source_path,
)
from ..research import render_brief, root_research_spec, root_thought_spec, thought_goal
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
    raise InvalidTaskRecord("Invalid saved root slice ID.")


def submit_task(
    data_dir: Path, task_id: str, *, config: Path, project_id: str, command: str = "gleaner",
    kind: str = "research",
) -> dict[str, object]:
    task = load_task(data_dir, task_id)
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

    with lock_initial_submission(data_dir, task_id) as workspace:
        saved = workspace.load()
        if saved is not None and saved.get("kind", "research") != kind:
            raise SubmissionError("Saved root slice kind has changed.")
        if saved is not None and any(saved.get(key) != value for key, value in target.items()):
            raise SubmissionError("Gleaner submission target has changed.")
        slice_id = _slice_id(saved)
        for item in attachments:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str):
                raise InvalidTaskRecord("Invalid saved attachment.")
            validate_source_path(item.get("path"))
            workspace.attachment(item["path"])
        build_spec = root_thought_spec if kind == "thought" else root_research_spec
        spec = build_spec(
            task_id=task_id, slice_id=slice_id, question=task["request"], attachments=attachments,
        )
        paths = {
            item["path"]: f"deepalpha/{task_id}/1/{slice_id}/{item['path']}"
            for item in spec["inputs"]
        }
        question = spec["question"]
        options = {}
        workspace.write_slice_file(slice_id, "spec.json", spec, immutable=True)
        if kind == "thought":
            brief = render_brief(spec, request=task["request"], conditions=task, paths=paths)
            workspace.write_slice_file(slice_id, "brief.md", brief, immutable=True)
            question = thought_goal(spec, paths[spec["inputs"][0]["path"]])
            options["slices"] = ["whole-section"]
        sources = {path: workspace.input_file(relative) for relative, path in paths.items()}
        digests = {path: file_digest(source) for path, source in sources.items()}
        if saved is not None and saved.get("source_sha256") != digests:
            raise SubmissionError("Saved submission sources have changed.")
        for path, source in sources.items():
            stage_source(root, path, source, digests[path])

        submission = build_document_submission(
            project_id=project_id, task_id=task_id, cycle=1, slice_id=slice_id,
            question=question, source_root=root, sources=list(sources),
            required_fields=spec["outputs"], **options,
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
        if kind == "thought":
            record["kind"] = kind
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
        **({"kind": kind} if kind == "thought" else {}),
    }
