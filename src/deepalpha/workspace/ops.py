"""Store the mutable per-task operating state (ops.json) and its task-level lock.

Public: lock_ops, load_ops, save_ops, new_ops. Depends only on atomic and errors; callers take .ops.lock
before any per-cycle lock.
"""

from collections.abc import Iterator
from contextlib import contextmanager
import fcntl
import json
from pathlib import Path

from .atomic import replace_text
from .errors import InvalidTaskRecord

OPS_KEYS = ("version", "current_cycle", "status", "reason", "last_closed_cycle", "next_review_at",
            "consumed_source", "pending_source", "target", "transition")
OPTIONAL_KEYS = ("failed",)  # {cycle, reason, at}: the first terminal failure of a cycle, pinned with its time
STATUSES = ("ready", "active", "next_cycle", "closed", "waiting_review", "failed", "stopped")


def new_ops(current_cycle: int = 1, status: str = "active") -> dict:
    """Return a fresh ops record for a task that starts its first cycle."""
    return {"version": 1, "current_cycle": current_cycle, "status": status, "reason": None,
            "last_closed_cycle": None, "next_review_at": None, "consumed_source": None,
            "pending_source": None, "target": None, "transition": None}


@contextmanager
def lock_ops(directory: Path) -> Iterator[Path]:
    """Hold the task-level lock that is taken before any per-cycle lock; yield the task directory."""
    with (directory / ".ops.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory


def load_ops(directory: Path) -> dict | None:
    """Return the checked ops record, or None for a task that was never managed."""
    try:
        record = json.loads((directory / "ops.json").read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (ValueError, RecursionError) as exc:
        raise InvalidTaskRecord("Invalid ops record.") from exc
    if (not isinstance(record, dict) or record.get("version") != 1 or not set(OPS_KEYS) <= set(record) <= set(OPS_KEYS + OPTIONAL_KEYS)
            or record["status"] not in STATUSES or type(record["current_cycle"]) is not int):
        raise InvalidTaskRecord("Invalid ops record.")
    return record


def save_ops(directory: Path, record: dict) -> None:
    """Replace ops.json in one atomic step."""
    replace_text(directory / "ops.json", json.dumps(record, ensure_ascii=False) + "\n")
