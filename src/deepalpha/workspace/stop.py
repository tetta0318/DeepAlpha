"""Store the user stop record (stop.json), the late-arrival query (drain.json) and the send-attempt marks.

Public: is_stopped, load_stop, publish_stop, load_drain, save_drain, mark_attempt, attempted_keys.
A stdlib-only leaf below workflow: it checks no task state, it only reads and writes these files.
"""

import json
from pathlib import Path

from .atomic import replace_text
from .errors import InvalidTaskRecord
from .report import write_once


def is_stopped(directory: Path) -> bool:
    """Whether a stop record was published (the stop is in force from that moment)."""
    return (directory / "stop.json").exists()


def _read(path: Path) -> dict | None:
    try:
        record = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as exc:
        raise InvalidTaskRecord(f"Invalid {path.name}.") from exc
    if not isinstance(record, dict):
        raise InvalidTaskRecord(f"Invalid {path.name}.")
    return record


def load_stop(directory: Path) -> dict | None:
    """Return the published stop record, or None."""
    return _read(directory / "stop.json")


def publish_stop(directory: Path, record: dict) -> dict:
    """Publish stop.json once; return the record that is stored (an earlier one wins)."""
    data = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    try:
        write_once(directory / "stop.json", data)
    except ValueError:
        pass  # a record already exists: it is the one to return
    return load_stop(directory)


def load_drain(directory: Path) -> dict | None:
    return _read(directory / "drain.json")


def save_drain(directory: Path, record: dict) -> None:
    replace_text(directory / "drain.json", json.dumps(record, ensure_ascii=False) + "\n")


def attempted_keys(directory: Path) -> set[tuple[int, str]]:
    """Return (cycle, key) of every registration that may have reached Gleaner through dispatch."""
    record = _read(directory / "attempts.json") or {"keys": []}
    return {(item["cycle"], item["key"]) for item in record["keys"]}


def mark_attempt(directory: Path, cycle: int, key: str) -> None:
    """Record, before the call, that this key may be sent (so a lost answer is told from never sent)."""
    record = _read(directory / "attempts.json") or {"keys": []}
    if (cycle, key) not in attempted_keys(directory):
        record["keys"].append({"cycle": cycle, "key": key})
        replace_text(directory / "attempts.json", json.dumps(record) + "\n")
