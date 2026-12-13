"""Call the public Gleaner CLI and validate its JSON response envelope."""

import hashlib
import json
from pathlib import Path
import re
import subprocess


class GleanerError(Exception):
    """A Gleaner operation could not be completed or confirmed.

    ``code`` names the reason; ``transient`` says whether retrying may help.
    """

    def __init__(self, message: str, *, code: str = "gleaner_error", transient: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.transient = transient


def valid_gleaner_task_id(value: object) -> bool:
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{32}", value) is not None


def checked_config(config: Path, expected_digest: str) -> bytes:
    raw = config.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_digest:
        raise GleanerError("Saved Gleaner config has changed.", code="config_changed")
    return raw


def run_command(executable: str, config: Path, command: str, *args: str) -> dict[str, object]:
    try:
        result = subprocess.run(
            [executable, "--config", str(config), "--json", command, *args],
            capture_output=True, encoding="utf-8", timeout=60,
        )
    except subprocess.TimeoutExpired as exc:
        raise GleanerError(
            f"Could not read a Gleaner {command} response.", code="command_timeout", transient=True
        ) from exc
    except UnicodeError as exc:
        raise GleanerError(
            f"Could not read a Gleaner {command} response.", code="response_unreadable", transient=True
        ) from exc
    try:
        response = json.loads(result.stdout)
    except (ValueError, RecursionError):
        response = None
    if result.returncode:
        error = response.get("error") if isinstance(response, dict) else None
        reported = (
            isinstance(response, dict) and response.get("ok") is False and isinstance(error, dict)
            and isinstance(error.get("code"), str)
        )
        reason = error.get("message") if isinstance(error, dict) else None
        message = f"Gleaner {command} failed: {reason or result.stderr.strip() or result.returncode}"
        if reported:
            raise GleanerError(message, code=error["code"])
        raise GleanerError(message, code="command_failed", transient=True)
    if response is None:
        raise GleanerError(
            f"Invalid Gleaner {command} response.", code="response_unreadable", transient=True
        )
    if (
        not isinstance(response, dict)
        or type(response.get("schema")) is not int
        or response["schema"] != 1
        or response.get("command") != command
        or response.get("ok") is not True
    ):
        raise GleanerError(f"Invalid Gleaner {command} response.", code="response_invalid")
    return response
