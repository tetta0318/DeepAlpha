"""Call the public Gleaner CLI and validate its JSON response envelope."""

import hashlib
import json
from pathlib import Path
import re
import subprocess


class GleanerError(Exception):
    """A Gleaner operation could not be completed or confirmed."""


def valid_gleaner_task_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def checked_config(config: Path, expected_digest: str) -> bytes:
    raw = config.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_digest:
        raise GleanerError("Saved Gleaner config has changed.")
    return raw


def run_command(executable: str, config: Path, command: str, *args: str) -> dict[str, object]:
    try:
        result = subprocess.run(
            [executable, "--config", str(config), "--json", command, *args],
            capture_output=True, encoding="utf-8", timeout=60,
        )
    except (subprocess.TimeoutExpired, UnicodeError) as exc:
        raise GleanerError(f"Could not read a Gleaner {command} response.") from exc
    try:
        response = json.loads(result.stdout)
    except (ValueError, RecursionError):
        response = {}
    if result.returncode:
        error = response.get("error") if isinstance(response, dict) else None
        reason = error.get("message") if isinstance(error, dict) else None
        raise GleanerError(f"Gleaner {command} failed: {reason or result.stderr.strip() or result.returncode}")
    if (
        not isinstance(response, dict)
        or type(response.get("schema")) is not int
        or response["schema"] != 1
        or response.get("command") != command
        or response.get("ok") is not True
    ):
        raise GleanerError(f"Invalid Gleaner {command} response.")
    return response
