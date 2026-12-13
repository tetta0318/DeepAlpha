"""Store the shared dispatch record (dispatch.json): ring position, last choice per class, reservation.

Public: lock_dispatch, load_dispatch, reserve, settle, release. Callers hold lock_dispatch first, then
.ops.lock, then the cycle lock. Depends only on atomic, errors (no workflow import: the choice is passed in as a callable).
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path
from uuid import UUID

from .atomic import replace_text
from .errors import InvalidTaskRecord

CLASSES = ("high", "normal", "low")
RING_SIZE = 7
KEYS = ("version", "position", "last", "reservation")
RESERVATION_KEYS = ("task_id", "cycle", "key", "position", "last")


def _invalid() -> InvalidTaskRecord:
    return InvalidTaskRecord("Invalid dispatch record.")


def _task_id(value: object, nullable: bool = False) -> bool:
    if value is None:
        return nullable
    try:
        return isinstance(value, str) and str(UUID(value)) == value and UUID(value).version == 4
    except ValueError:
        return False


def _position_ok(position: object, last: object) -> bool:
    return (type(position) is int and 0 <= position < RING_SIZE and isinstance(last, dict)
            and set(last) == set(CLASSES) and all(_task_id(last[name], True) for name in CLASSES))


def _check(record: object) -> dict:
    if (not isinstance(record, dict) or set(record) != set(KEYS) or record["version"] != 1
            or type(record["version"]) is not int or not _position_ok(record["position"], record["last"])):
        raise _invalid()
    held = record["reservation"]
    if held is not None and (
            not isinstance(held, dict) or set(held) != set(RESERVATION_KEYS) or not _task_id(held["task_id"])
            or type(held["cycle"]) is not int or held["cycle"] < 1 or not isinstance(held["key"], str)
            or not held["key"] or not _position_ok(held["position"], held["last"])):
        raise _invalid()
    return record


@contextmanager
def lock_dispatch(data_dir: Path) -> Iterator[Path]:
    """Hold the outermost lock (before .ops.lock and any cycle lock); yield the data directory."""
    with (data_dir / ".dispatch.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield data_dir


def load_dispatch(data_dir: Path) -> dict:
    """Return the checked record; a missing file is a fresh record. Raise InvalidTaskRecord if damaged."""
    try:
        text = (data_dir / "dispatch.json").read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"version": 1, "position": 0, "last": {name: None for name in CLASSES}, "reservation": None}
    try:
        return _check(json.loads(text))
    except (ValueError, RecursionError) as exc:
        raise _invalid() from exc


def _save(data_dir: Path, record: dict) -> None:
    replace_text(data_dir / "dispatch.json", json.dumps(_check(record), ensure_ascii=False) + "\n")


def reserve(data_dir: Path, pick: Callable[[dict], tuple[str, dict] | None],
            describe: Callable[[str], tuple[int, str]]) -> dict | None:
    """Return the reservation (saved with one replacement), or None when idle (nothing is written).

    An existing reservation is returned again unchanged, ignoring pick, until settled or released.
    pick(record) is allocation.choose bound to the candidates; describe(task_id) -> (cycle, key) is called once for a new choice. Caller holds lock_dispatch.
    """
    record = load_dispatch(data_dir)
    if record["reservation"] is not None:
        return record["reservation"]
    chosen = pick(record)
    if chosen is None:
        return None
    task_id, after = chosen
    cycle, key = describe(task_id)
    held = {"task_id": task_id, "cycle": cycle, "key": key, **after}
    _save(data_dir, {**record, "reservation": held})
    return held


def settle(data_dir: Path) -> None:
    """Apply the reserved position and last choice and clear the reservation in one replacement."""
    record = load_dispatch(data_dir)
    held = record["reservation"]
    if held is not None:
        _save(data_dir, {"version": 1, "position": held["position"], "last": held["last"], "reservation": None})


def release(data_dir: Path) -> None:
    """Clear the reservation without moving the position (a stopped task whose old key was not submitted)."""
    record = load_dispatch(data_dir)
    if record["reservation"] is not None:
        _save(data_dir, {**record, "reservation": None})
