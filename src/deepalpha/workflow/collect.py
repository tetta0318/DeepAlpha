"""Collect the initial research slice and preserve its last verified result."""

from pathlib import Path

from ..gleaner import document_result, document_status
from ..workspace import InvalidTaskRecord, load_task, lock_initial_submission


def _source_mapping(
    task_id: str, slice_id: str, attachments: object, sources: object
) -> dict[str, str]:
    if not isinstance(attachments, list) or not isinstance(sources, list) or len(attachments) != len(sources):
        raise InvalidTaskRecord("Saved submission sources do not match task attachments.")
    mapping = {}
    for attachment, source in zip(attachments, sources):
        path = attachment.get("path") if isinstance(attachment, dict) else None
        if not isinstance(path, str) or source != f"deepalpha/{task_id}/1/{slice_id}/{path}":
            raise InvalidTaskRecord("Saved submission source does not match a task attachment.")
        mapping[source] = path
    return mapping


def collect_task(data_dir: Path, task_id: str, *, command: str = "gleaner") -> dict[str, object]:
    task = load_task(data_dir, task_id)
    if task.get("cycle") != 1:
        raise InvalidTaskRecord("The task has no initial research submission.")
    with lock_initial_submission(data_dir, task_id) as workspace:
        saved = workspace.load()
        if saved is None or saved.get("gleaner_task_id") is None:
            raise InvalidTaskRecord("Gleaner task ID has not been confirmed.")
        submitted = saved.get("submission")
        config = saved.get("gleaner_config")
        config_digest = saved.get("gleaner_config_sha256")
        slice_id = saved.get("slice_id")
        if not isinstance(submitted, dict) or not all(
            isinstance(value, str) and value for value in (config, config_digest, slice_id)
        ):
            raise InvalidTaskRecord("Invalid saved Gleaner submission.")
        project_id = submitted.get("project_id")
        if not isinstance(project_id, str) or not project_id:
            raise InvalidTaskRecord("Invalid saved Gleaner project ID.")
        gleaner_task_id = saved["gleaner_task_id"]
        status = document_status(command, Path(config), config_digest, gleaner_task_id, project_id)
        result_summary = {
            "task_id": task_id,
            "cycle": 1,
            "slice_id": slice_id,
            "gleaner_task_id": gleaner_task_id,
            **status,
        }
        if status["status"] != "completed":
            workspace.save_collection(result_summary)
            return result_summary

        payload = submitted.get("payload")
        if (
            not isinstance(payload, dict)
            or not isinstance(payload.get("goal"), str)
            or not isinstance(payload.get("required_fields"), list)
            or not all(isinstance(field, str) for field in payload["required_fields"])
            or not {"summary", "source_references"} <= set(payload["required_fields"])
        ):
            raise InvalidTaskRecord("Invalid saved Gleaner payload.")
        mapping = _source_mapping(task_id, slice_id, task.get("attachments"), payload.get("sources"))
        result, artifact = document_result(Path(config), config_digest, gleaner_task_id, payload)
        result_summary.update(
            artifact=artifact,
            sources=[
                {"source": source, "attachment": mapping[source]}
                for source in result["source_references"]
            ],
        )
        workspace.save_collection(result_summary)
        return {**result_summary, "result": result}
