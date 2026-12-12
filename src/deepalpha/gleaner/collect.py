"""Read the Gleaner status and validate artifacts produced by document synthesis."""

import hashlib
import json
from pathlib import Path

from .client import GleanerError, checked_config, run_command, valid_gleaner_task_id


def document_status(
    command: str, config: Path, config_digest: str, task_id: str, project_id: str
) -> dict[str, object]:
    if not valid_gleaner_task_id(task_id):
        raise GleanerError("Gleaner task ID has not been confirmed.")
    checked_config(config, config_digest)
    response = run_command(command, config, "status", "--all")
    tasks = response.get("tasks")
    if not isinstance(tasks, dict) or not isinstance(tasks.get("list"), list):
        raise GleanerError("Invalid Gleaner status task list.")
    matching = [
        row for row in tasks["list"]
        if isinstance(row, dict) and row.get("task_id") == task_id
    ]
    if (
        len(matching) != 1
        or matching[0].get("project_id") != project_id
        or matching[0].get("workload") != "document-synthesis v1"
    ):
        raise GleanerError("Gleaner status did not identify the saved task uniquely.")
    row = matching[0]
    state = row.get("state")
    revision = row.get("checkpoint_revision")
    reason = row.get("reason")
    block = row.get("block")
    if (
        not isinstance(state, str)
        or type(revision) is not int
        or revision < 0
        or (reason is not None and not isinstance(reason, str))
        or (block is not None and not isinstance(block, dict))
    ):
        raise GleanerError("Invalid Gleaner task status.")
    if state in {"queued", "active", "blocked"}:
        status = "partial" if revision else "waiting"
    elif state == "succeeded":
        status = "completed"
    elif state in {"failed", "cancelled", "expired"}:
        status = "failed"
    else:
        raise GleanerError(f"Unknown Gleaner task state: {state}")
    return {
        "gleaner_state": state,
        "status": status,
        "checkpoint_revision": revision,
        "reason": reason,
        "block": block,
    }


def document_result(
    config: Path, config_digest: str, task_id: str, payload: dict[str, object]
) -> tuple[dict[str, object], dict[str, str]]:
    if not valid_gleaner_task_id(task_id):
        raise GleanerError("Gleaner task ID has not been confirmed.")
    raw_config = checked_config(config, config_digest)
    relative = f"{task_id}/result.json"
    try:
        configured_root = json.loads(raw_config)["paths"]["artifact_root"]
        if not isinstance(configured_root, str) or not configured_root.strip():
            raise ValueError("empty artifact root")
        root = (config.parent / configured_root).resolve(strict=True)
        path = (root / relative).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise GleanerError("Gleaner result must be a regular file inside the artifact root.")
        raw = path.read_bytes()
        result = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        raise GleanerError("Could not read the Gleaner result artifact.") from exc
    if (
        not isinstance(result, dict)
        or type(result.get("artifact_version")) is not int
        or result["artifact_version"] != 1
        or result.get("task_id") != task_id
        or result.get("goal") != payload["goal"]
        or not isinstance(result.get("summary"), str)
        or not result["summary"].strip()
    ):
        raise GleanerError("Gleaner result does not match the submitted task.")
    fields = result.get("fields")
    references = result.get("source_references")
    if (
        not isinstance(references, list)
        or not references
        or any(not isinstance(ref, str) or not ref.strip() or ref not in payload["sources"] for ref in references)
    ):
        raise GleanerError("Gleaner result has missing or invalid source references.")
    for field in payload["required_fields"]:
        if field == "source_references":
            continue
        value = fields.get(field) if isinstance(fields, dict) else None
        if not isinstance(value, str) or not value.strip():
            raise GleanerError(f"Gleaner result is missing required field: {field}")
    return result, {"path": relative, "sha256": hashlib.sha256(raw).hexdigest()}
