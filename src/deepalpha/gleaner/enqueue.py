"""Stage immutable inputs and enqueue submissions through the public Gleaner CLI."""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import NamedTemporaryFile


class SubmissionError(Exception):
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
        raise SubmissionError("Invalid Gleaner config document workspace root.") from exc
    if not root.is_dir():
        raise SubmissionError("Gleaner document workspace root must be a directory.")
    return config, hashlib.sha256(raw).hexdigest(), root


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    if not path.is_file():
        raise SubmissionError(f"Source is not a regular file: {path}")
    with path.open("rb") as source:
        for block in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def stage_source(root: Path, relative: str, source: Path, digest: str) -> None:
    target = root / relative
    if target.resolve() != target:
        raise SubmissionError(f"Staged source path contains a symbolic link: {relative}")
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if file_digest(target) != digest:
            raise SubmissionError(f"Staged source has changed: {relative}")
        return
    with NamedTemporaryFile(dir=target.parent) as pending:
        with source.open("rb") as stream:
            shutil.copyfileobj(stream, pending)
        pending.flush()
        if file_digest(Path(pending.name)) != digest:
            raise SubmissionError(f"Source changed during staging: {relative}")
        try:
            os.link(pending.name, target)
        except FileExistsError:
            if file_digest(target) != digest:
                raise SubmissionError(f"Staged source has changed: {relative}")


def enqueue_document(
    command: str, config: Path, config_digest: str, submission: dict[str, object]
) -> tuple[str, bool]:
    if hashlib.sha256(config.read_bytes()).hexdigest() != config_digest:
        raise SubmissionError("Gleaner config changed before enqueue.")
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8") as payload:
            json.dump(submission, payload, ensure_ascii=False)
            payload.flush()
            result = subprocess.run(
                [command, "--config", str(config), "--json", "enqueue", payload.name],
                capture_output=True, encoding="utf-8", timeout=60,
            )
    except (subprocess.TimeoutExpired, UnicodeError) as exc:
        raise SubmissionError("Could not read a Gleaner enqueue response.") from exc
    try:
        response = json.loads(result.stdout)
    except (ValueError, RecursionError):
        response = {}
    if result.returncode:
        error = response.get("error") if isinstance(response, dict) else None
        reason = error.get("message") if isinstance(error, dict) else None
        raise SubmissionError(f"Gleaner enqueue failed: {reason or result.stderr.strip() or result.returncode}")
    if (
        not isinstance(response, dict)
        or type(response.get("schema")) is not int
        or response["schema"] != 1
        or response.get("command") != "enqueue"
        or response.get("ok") is not True
        or response.get("project_id") != submission["project_id"]
        or response.get("workload") != "document-synthesis v1"
        or not isinstance(response.get("task_id"), str)
        or not re.fullmatch(r"[0-9a-f]{32}", response["task_id"])
        or type(response.get("duplicate")) is not bool
    ):
        raise SubmissionError("Invalid Gleaner enqueue response.")
    return response["task_id"], response["duplicate"]
