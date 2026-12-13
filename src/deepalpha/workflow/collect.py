"""Collect a registered slice and commit its verified result under the caller's lock."""

from pathlib import Path

from ..failpoint import failpoint
from ..gleaner import GleanerError, SubmissionError, document_result, document_status
from ..research import validate_spec
from ..workspace import InvalidTaskRecord, is_stopped, load_task, lock_initial_submission
from .catalog import load_catalog
from .cycle import thought_root_spec
from .thought import collect_decision


def _source_mapping(
    task_id: str, slice_id: str, attachments: object, sources: object, cycle: int = 1
) -> dict[str, str]:
    if not isinstance(attachments, list) or not isinstance(sources, list) or len(attachments) != len(sources):
        raise InvalidTaskRecord("Saved submission sources do not match task attachments.")
    mapping = {}
    for attachment, source in zip(attachments, sources):
        path = attachment.get("path") if isinstance(attachment, dict) else None
        if not isinstance(path, str) or source != f"deepalpha/{task_id}/{cycle}/{slice_id}/{path}":
            raise InvalidTaskRecord("Saved submission source does not match a task attachment.")
        mapping[source] = path
    return mapping


def collect_task(data_dir: Path, task_id: str, *, command: str = "gleaner", cycle: int = 1) -> dict[str, object]:
    task = load_task(data_dir, task_id)
    if task.get("cycle") != 1:
        raise InvalidTaskRecord("The task has no initial research submission.")
    with lock_initial_submission(data_dir, task_id, cycle) as workspace:
        if is_stopped(workspace.directory):
            raise SubmissionError("The task is stopped.", code="task_stopped")
        load_catalog(workspace.directory, workspace.cycle_state())  # verify before any Gleaner call
        return collect_slice(workspace, task, command)


def collect_slice(workspace, task, command, status=None):
    """Collect one registered slice under the caller's cycle lock.

    ``status`` is an already fetched ``document_statuses`` entry (a dict, or the
    GleanerError that query produced for this task); None queries Gleaner here.
    """
    task_id = task["task_id"]
    cycle = workspace.cycle_number
    saved = workspace.load()
    if saved is None or saved.get("gleaner_task_id") is None:
        raise InvalidTaskRecord("Gleaner task ID has not been confirmed.")
    key = saved.get("idempotency_key")  # absent only in hand-written fixtures; staged sources are checked below
    if key is not None and not str(key).startswith(f"deepalpha:{task_id}:{cycle}:"):
        raise InvalidTaskRecord("Saved submission belongs to another cycle.")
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
    if isinstance(status, GleanerError):
        raise status
    if status is None:
        status = document_status(command, Path(config), config_digest, gleaner_task_id, project_id)
    result_summary = {
        "task_id": task_id,
        "cycle": cycle,
        "slice_id": slice_id,
        "gleaner_task_id": gleaner_task_id,
        **status,
    }
    kind = saved.get("kind", "research")
    if kind not in ("research", "thought"):
        raise InvalidTaskRecord("Unknown saved root slice kind.")
    if kind == "thought":
        result_summary["kind"] = kind
    if status["status"] != "completed":
        workspace.save_collection(result_summary)
        if status["status"] == "failed":
            failpoint("collect.committed")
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
    inputs = task.get("attachments")
    if kind == "thought" or workspace.slice_id is not None:
        spec = validate_spec(workspace.read_slice_file(slice_id, "spec.json"))
        if (spec["task_id"], spec["slice_id"], spec["kind"], spec["outputs"]) != (
                task_id, slice_id, kind, payload["required_fields"]):
            raise InvalidTaskRecord("Saved spec does not match the submission.")
        if workspace.slice_id is None and spec != thought_root_spec(task, slice_id, workspace.cycle_state()):
            raise InvalidTaskRecord("Saved thought spec does not match the root submission.")
        inputs = spec["inputs"]
    mapping = _source_mapping(task_id, saved.get("source_slice_id", slice_id), inputs, payload.get("sources"), cycle)
    result, artifact = document_result(Path(config), config_digest, gleaner_task_id, payload)
    if kind == "thought":
        catalog = load_catalog(workspace.directory, workspace.cycle_state()) if spec["spec_version"] == 2 else None
        return collect_decision(workspace, spec, mapping, result, {**result_summary, "artifact": artifact},
                                catalog=catalog)
    result_summary.update(
        artifact=artifact,
        sources=[
            {"source": source, "attachment": mapping[source]}
            for source in result["source_references"]
        ],
    )
    if workspace.slice_id is not None:
        result_summary["summary"] = result["fields"]["summary"]
    workspace.save_collection(result_summary)
    failpoint("collect.committed")
    return {**result_summary, "result": result}
