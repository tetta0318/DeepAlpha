"""Stage immutable inputs and enqueue submissions through the public Gleaner CLI."""

import hashlib
import json
import os
from pathlib import Path
import shutil
from tempfile import NamedTemporaryFile

from .client import GleanerError, checked_config, run_command, valid_gleaner_task_id


class SubmissionError(GleanerError):
    """A Gleaner submission could not be prepared or confirmed."""


def submission_target(config: Path) -> tuple[Path, str, Path]:
    config = config.resolve()
    raw = config.read_bytes()
    try:
        configured_root = json.loads(raw)["paths"]["workspace_roots"]["document-synthesis"]
        if not isinstance(configured_root, str) or not configured_root.strip():
            raise ValueError("empty document workspace root")
        root = (config.parent / configured_root).resolve()
    except (ValueError, TypeError, KeyError) as exc:
        raise SubmissionError("Invalid Gleaner config document workspace root.", code="config_invalid") from exc
    if not root.is_dir():
        raise SubmissionError("Gleaner document workspace root must be a directory.", code="config_invalid")
    return config, hashlib.sha256(raw).hexdigest(), root


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    if not path.is_file():
        raise SubmissionError(f"Source is not a regular file: {path}", code="source_unreadable")
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def stage_source(root: Path, relative: str, source: Path, digest: str) -> None:
    target = root / relative
    if target.resolve() != target:
        raise SubmissionError(
            f"Staged source path contains a symbolic link: {relative}", code="staged_source_changed"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if file_digest(target) != digest:
            raise SubmissionError(f"Staged source has changed: {relative}", code="staged_source_changed")
        return
    with NamedTemporaryFile(dir=target.parent) as pending:
        with source.open("rb") as stream:
            shutil.copyfileobj(stream, pending)
        pending.flush()
        if file_digest(Path(pending.name)) != digest:
            raise SubmissionError(f"Source changed during staging: {relative}", code="source_unreadable")
        try:
            os.link(pending.name, target)
        except FileExistsError:
            if file_digest(target) != digest:
                raise SubmissionError(f"Staged source has changed: {relative}", code="staged_source_changed")


def enqueue_document(
    command: str, config: Path, config_digest: str, submission: dict[str, object]
) -> tuple[str, bool]:
    with NamedTemporaryFile(mode="w", encoding="utf-8") as payload:
        json.dump(submission, payload, ensure_ascii=False)
        payload.flush()
        checked_config(config, config_digest)
        response = run_command(command, config, "enqueue", payload.name)
    if (
        response.get("project_id") != submission["project_id"]
        or response.get("workload") != "document-synthesis v1"
        or not valid_gleaner_task_id(response.get("task_id"))
        or type(response.get("duplicate")) is not bool
    ):
        raise SubmissionError("Invalid Gleaner enqueue response.", code="response_invalid")
    return response["task_id"], response["duplicate"]
