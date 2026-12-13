"""Build Gleaner submission payloads without depending on DeepAlpha storage."""

from collections.abc import Sequence
from pathlib import Path
from uuid import UUID

from .client import GleanerError
from .collect import document_result, document_status, document_statuses
from .enqueue import SubmissionError, enqueue_document, file_digest, stage_source, submission_target


__all__ = [
    "GleanerError", "SubmissionError", "build_document_submission", "document_result",
    "document_status", "document_statuses", "enqueue_document", "file_digest",
    "stage_source", "submission_target", "validate_source_path",
]


def _validate_id(value: str, field: str) -> None:
    error = f"{field} must be a canonical UUID v4."
    if not isinstance(value, str):
        raise ValueError(error)
    try:
        task_uuid = UUID(value)
    except ValueError as exc:
        raise ValueError(error) from exc
    if task_uuid.version != 4 or str(task_uuid) != value:
        raise ValueError(error)


def validate_source_path(source: str) -> None:
    if (
        not isinstance(source, str)
        or len(source) > 512
        or "\\" in source
        or "\x00" in source
        or any(part in ("", ".", "..") for part in source.split("/"))
    ):
        raise ValueError(f"Source must be a relative POSIX path: {source!r}")


def _validate_source(root: Path, source: str) -> None:
    validate_source_path(source)
    try:
        path = (root / source).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            raise ValueError(f"Source must be a regular file inside the source root: {source!r}")
        with path.open("rb"):
            pass
    except (OSError, RuntimeError) as exc:
        raise ValueError(f"Source is not readable: {source!r}") from exc


def _validate_names(
    required_fields: Sequence[str], slices: Sequence[str]
) -> tuple[list[str], list[str]]:
    if isinstance(required_fields, (str, bytes)) or isinstance(slices, (str, bytes)):
        raise ValueError("required_fields and slices must be sequences of names.")
    fields, names = list(required_fields), list(slices)
    if not all(isinstance(name, str) for name in fields + names):
        raise ValueError("required_fields and slices must hold strings.")
    base = {"summary", "source_references"}
    if (
        not base <= set(fields) or not set(fields) <= base | {"decision_json"}
        or len(set(fields)) != len(fields)
    ):
        raise ValueError("required_fields must hold summary and source_references, optionally decision_json, without repeats.")
    if not names or len(set(names)) != len(names) or not set(names) <= {"one-source", "whole-section"}:
        raise ValueError("slices must be a non-empty unique list of one-source and whole-section.")
    return fields, names


def build_document_submission(
    *,
    project_id: str,
    task_id: str,
    cycle: int,
    slice_id: str,
    question: str,
    source_root: Path,
    sources: Sequence[str],
    required_fields: Sequence[str] = ("summary", "source_references"),
    slices: Sequence[str] = ("one-source", "whole-section"),
) -> dict[str, object]:
    """Convert a saved slice and its staged sources to document-synthesis v1 JSON.

    required_fields must hold summary and source_references, may add decision_json,
    and must not repeat; slices is a non-empty unique list of one-source / whole-section.
    """
    _validate_id(task_id, "Task ID")
    _validate_id(slice_id, "Slice ID")
    if type(cycle) is not int or cycle < 1:
        raise ValueError("Cycle must be a positive integer.")
    key = f"deepalpha:{task_id}:{cycle}:{slice_id}"
    if len(key) > 200:
        raise ValueError("The cycle number makes the idempotency key too long.")
    if not isinstance(project_id, str) or not project_id.strip() or len(project_id) > 200:
        raise ValueError("Project ID must be a non-empty string of at most 200 characters.")
    if not isinstance(question, str) or not question.strip() or len(question) > 2000:
        raise ValueError("Question must be non-empty text of at most 2000 characters.")
    if isinstance(sources, (str, bytes)) or not 1 <= len(sources) <= 50:
        raise ValueError("Provide between 1 and 50 source paths.")
    fields, slice_names = _validate_names(required_fields, slices)
    source_paths = list(sources)
    try:
        root = Path(source_root).resolve(strict=True)
    except (OSError, RuntimeError) as exc:
        raise ValueError("Source root is not readable.") from exc
    if not root.is_dir():
        raise ValueError("Source root must be a directory.")
    for source in source_paths:
        _validate_source(root, source)
    if len(set(source_paths)) != len(source_paths):
        raise ValueError("Source paths must be unique.")

    return {
        "schema_version": 1,
        "project_id": project_id,
        "idempotency_key": key,
        "workload": {"kind": "document-synthesis", "version": 1},
        "priority": 10,
        "dependencies": [],
        "deadline_at": None,
        "slices": slice_names,
        "payload": {
            "goal": question,
            "sources": source_paths,
            "required_fields": fields,
        },
    }
