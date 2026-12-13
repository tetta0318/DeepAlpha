"""Store the immutable local notifications of a task (events/<n>-<type>.json) and list them in order.

Public: EVENT_TYPES, write_event, load_events. A stdlib-only leaf: it never derives an event, so the same
record always gives the same bytes and a repeat write converges on the file that is already there.
"""

import json
from pathlib import Path
import re

from .errors import InvalidTaskRecord, check_cycle
from .report import ResultConflict, write_once

EVENT_TYPES = ("report", "failed", "stopped")
_KEYS = {"task_id", "cycle", "type", "reason", "at", "report", "changes"}
_NAME = re.compile(r"([1-9][0-9]*)-(report|failed|stopped)\.json")


def _check(record: dict) -> None:
    if (not isinstance(record, dict) or set(record) != _KEYS or record["type"] not in EVENT_TYPES
            or type(record["cycle"]) is not int or record["cycle"] < 1
            or not (record["at"] is None or isinstance(record["at"], str))):
        raise InvalidTaskRecord("Invalid event record.")


def event_bytes(record: dict) -> bytes:
    """Return the canonical bytes of an event record."""
    _check(record)
    return (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")


def write_event(directory: Path, record: dict) -> str:
    """Publish events/<cycle>-<type>.json once (a repeat of the same record is a no-op); return its SHA-256."""
    data = event_bytes(record)
    path = directory / "events" / f"{check_cycle(record['cycle'])}-{record['type']}.json"
    try:
        return write_once(path, data)
    except ResultConflict as exc:
        raise InvalidTaskRecord(f"An event differs from its stored file: {path.name}") from exc


def load_events(directory: Path) -> list[dict]:
    """Return the stored events by cycle, then by occurrence time and type order within the cycle."""
    found = []
    for path in (directory / "events").glob("*.json"):
        match = _NAME.fullmatch(path.name)
        if match is None:
            continue
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
            _check(record)
        except (ValueError, RecursionError) as exc:
            raise InvalidTaskRecord(f"Invalid event file: {path.name}") from exc
        if (record["cycle"], record["type"]) != (int(match[1]), match[2]):
            raise InvalidTaskRecord(f"Invalid event file: {path.name}")
        found.append(record)
    return sorted(found, key=lambda r: (r["cycle"], r["at"] or "", EVENT_TYPES.index(r["type"])))
