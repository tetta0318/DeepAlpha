"""Read the Gleaner status and validate artifacts produced by document synthesis."""

import hashlib
import json
from pathlib import Path

from .client import GleanerError, checked_config, run_command, valid_gleaner_task_id


def _text(value: object) -> str | None:
    return value if isinstance(value, str) else None


def _text_list(value: object) -> list[str] | None:
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return list(value)
    return None


def _attempt_fields(item: object) -> dict[str, object] | None:
    if not isinstance(item, dict):
        return None
    ordinal = item.get("ordinal")
    return {
        "ordinal": ordinal if type(ordinal) is int else None,
        "attempt_id": _text(item.get("attempt_id")),
        "phase": _text(item.get("phase")),
        "terminal_status": _text(item.get("terminal_status")),
        "settlement_state": _text(item.get("settlement_state")),
        "recovery_reason": _text(item.get("recovery_reason")),
    }


def _scheduler(response: dict[str, object]) -> dict[str, object]:
    """Pick the scheduler-wide diagnostics; missing or malformed items become None."""
    control = response.get("control") if isinstance(response.get("control"), dict) else {}
    decision = response.get("decision") if isinstance(response.get("decision"), dict) else {}
    outstanding = response.get("outstanding_settlement")
    if isinstance(outstanding, list):
        outstanding = [
            {key: _text(item.get(key)) for key in ("attempt_id", "phase", "settlement_state", "recovery_reason")}
            for item in outstanding if isinstance(item, dict)
        ]
    else:
        outstanding = None
    return {
        "now": _text(response.get("now")),
        "reasons": _text_list(response.get("reasons")),
        "categories": _text_list(response.get("categories")),
        "control": {
            "paused": control.get("paused") if isinstance(control.get("paused"), bool) else None,
            "stopped": control.get("stopped") if isinstance(control.get("stopped"), bool) else None,
        },
        "decision": {
            "action": _text(decision.get("action")),
            "reasons": _text_list(decision.get("reasons")),
            "next_check_at": _text(decision.get("next_check_at")),
        },
        "next_check_at": _text(response.get("next_check_at")),
        "outstanding_settlement": outstanding,
    }


def _task_status(rows: list[object], task_id: str, project_id: str) -> dict[str, object]:
    if not valid_gleaner_task_id(task_id):
        raise GleanerError(
            "Gleaner task ID has not been confirmed.", code="task_id_unconfirmed"
        )
    matching = [row for row in rows if isinstance(row, dict) and row.get("task_id") == task_id]
    if (
        len(matching) != 1
        or matching[0].get("project_id") != project_id
        or matching[0].get("workload") != "document-synthesis v1"
    ):
        raise GleanerError(
            "Gleaner status did not identify the saved task uniquely.", code="status_task_missing"
        )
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
        raise GleanerError("Invalid Gleaner task status.", code="response_invalid")
    if state in {"queued", "active", "blocked"}:
        status = "partial" if revision else "waiting"
    elif state == "succeeded":
        status = "completed"
    elif state in {"failed", "cancelled", "expired"}:
        status = "failed"
    else:
        raise GleanerError(f"Unknown Gleaner task state: {state}", code="status_unknown_state")
    attempts = row.get("attempts")
    return {
        "gleaner_state": state,
        "status": status,
        "checkpoint_revision": revision,
        "reason": reason,
        "block": block,
        "retry_at": _text(row.get("retry_at")),
        "cancel_requested": row.get("cancel_requested") if isinstance(row.get("cancel_requested"), bool) else None,
        "attempt": _attempt_fields(attempts[-1]) if isinstance(attempts, list) and attempts else None,
    }


def _status_response(command: str, config: Path, config_digest: str) -> tuple[dict, list]:
    checked_config(config, config_digest)
    response = run_command(command, config, "status", "--all")
    tasks = response.get("tasks")
    if not isinstance(tasks, dict) or not isinstance(tasks.get("list"), list):
        raise GleanerError("Invalid Gleaner status task list.", code="response_invalid")
    return response, tasks["list"]


def document_status(
    command: str, config: Path, config_digest: str, task_id: str, project_id: str
) -> dict[str, object]:
    if not valid_gleaner_task_id(task_id):
        raise GleanerError("Gleaner task ID has not been confirmed.", code="task_id_unconfirmed")
    _, rows = _status_response(command, config, config_digest)
    return _task_status(rows, task_id, project_id)


def document_statuses(
    command: str, config: Path, config_digest: str, project_id: str, task_ids: list[str]
) -> dict[str, dict]:
    """Query ``status --all`` once; map each task ID to a status dict or a GleanerError."""
    response, rows = _status_response(command, config, config_digest)
    tasks: dict[str, object] = {}
    for task_id in task_ids:
        try:
            tasks[task_id] = _task_status(rows, task_id, project_id)
        except GleanerError as exc:
            tasks[task_id] = exc
    return {"scheduler": _scheduler(response), "tasks": tasks}


def document_result(
    config: Path, config_digest: str, task_id: str, payload: dict[str, object]
) -> tuple[dict[str, object], dict[str, str]]:
    if not valid_gleaner_task_id(task_id):
        raise GleanerError("Gleaner task ID has not been confirmed.", code="task_id_unconfirmed")
    raw_config = checked_config(config, config_digest)
    relative = f"{task_id}/result.json"
    try:
        configured_root = json.loads(raw_config)["paths"]["artifact_root"]
        if not isinstance(configured_root, str) or not configured_root.strip():
            raise ValueError("empty artifact root")
        root = (config.parent / configured_root).resolve(strict=True)
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        raise GleanerError(
            "Could not read the Gleaner result artifact.", code="config_invalid"
        ) from exc
    try:
        path = (root / relative).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise GleanerError(
                "Gleaner result must be a regular file inside the artifact root.", code="result_invalid"
            )
        raw = path.read_bytes()
        result = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RuntimeError, TypeError, KeyError) as exc:
        raise GleanerError(
            "Could not read the Gleaner result artifact.", code="result_unavailable", transient=True
        ) from exc
    if (
        not isinstance(result, dict)
        or type(result.get("artifact_version")) is not int
        or result["artifact_version"] != 1
        or result.get("task_id") != task_id
        or result.get("goal") != payload["goal"]
        or not isinstance(result.get("summary"), str)
        or not result["summary"].strip()
    ):
        raise GleanerError("Gleaner result does not match the submitted task.", code="result_invalid")
    fields = result.get("fields")
    references = result.get("source_references")
    if (
        not isinstance(references, list)
        or not references
        or any(not isinstance(ref, str) or not ref.strip() or ref not in payload["sources"] for ref in references)
    ):
        raise GleanerError("Gleaner result has missing or invalid source references.", code="result_invalid")
    for field in payload["required_fields"]:
        if field == "source_references":
            continue
        value = fields.get(field) if isinstance(fields, dict) else None
        if not isinstance(value, str) or not value.strip():
            raise GleanerError(f"Gleaner result is missing required field: {field}", code="result_invalid")
    return result, {"path": relative, "sha256": hashlib.sha256(raw).hexdigest()}
