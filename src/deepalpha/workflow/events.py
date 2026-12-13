"""Derive the notifications of a task from its records and store the missing ones.

Public: sync_events (write what is missing, return nothing), list_events (sync, then every event in order).
The sources are the cycle outcomes, ops.json ``failed`` and stop.json, each with a time pinned when it was
written, so the same occurrence always gives the same file. Takes no lock: files are atomic and write-once.
"""

from pathlib import Path

from ..failpoint import failpoint
from ..workspace import EVENT_TYPES, InitialSubmission, load_events, load_ops, load_stop, write_event


def _event(task_id, cycle, kind, reason, at, report=None, changes=None) -> dict:
    return {"task_id": task_id, "cycle": cycle, "type": kind, "reason": reason, "at": at,
            "report": report, "changes": changes}


def _states(directory, last):
    for number in range(1, last + 1):
        try:
            yield number, InitialSubmission(directory, cycle=number).cycle_state()
        except FileNotFoundError:
            continue


def _derive(directory: Path, task_id: str) -> list[dict]:
    """Events of a managed task: the outcome of every closed cycle, the pinned failure and the stop record."""
    ops, stop = load_ops(directory), load_stop(directory)
    last = max(1 if ops is None else ops["current_cycle"], 1 if stop is None else stop["cycle"])
    found = []
    if ops is not None:
        for number, state in _states(directory, last):
            outcome = state.get("outcome")
            if outcome is not None:
                found.append(_event(task_id, number, "report", outcome["reason"], outcome["closed_at"],
                                    outcome["report"], outcome.get("changes")))
    failed = (ops or {}).get("failed")
    if failed is not None:
        found.append(_event(task_id, failed["cycle"], "failed", failed["reason"], failed["at"]))
    if stop is not None:
        found.append(_event(task_id, stop["cycle"], "stopped", stop["reason"], stop["stopped_at"], stop.get("report")))
    return found


def _legacy(directory: Path, task_id: str, known: set) -> list[dict]:
    """Closed or failed cycles that no record pins (one-time tasks): shown from the saved state, never written."""
    found = []
    for number, state in _states(directory, 1 if load_ops(directory) is None else load_ops(directory)["current_cycle"]):
        cycle, tree = state.get("single_cycle", {}), state.get("tree", {})
        if cycle.get("status") == "closed" and (number, "report") not in known and "outcome" not in state:
            found.append(_event(task_id, number, "report", cycle["report"]["kind"], None, cycle["report"],
                                cycle.get("changes")))
        elif tree.get("status") in ("failed", "stalled") and (number, "failed") not in known:
            found.append(_event(task_id, number, "failed", tree.get("reason"), None))
    return found


def sync_events(directory: Path, task_id: str) -> None:
    """Write the notifications that the saved records imply and that are missing; a repeat changes nothing."""
    for record in _derive(directory, task_id):
        if not (directory / "events" / f"{record['cycle']}-{record['type']}.json").exists():
            failpoint("event.written")
        write_event(directory, record)


def list_events(directory: Path, task_id: str) -> list[dict]:
    """Return the events of the task by cycle, then by time and type within the cycle."""
    sync_events(directory, task_id)
    stored = load_events(directory)
    merged = stored + _legacy(directory, task_id, {(e["cycle"], e["type"]) for e in stored})
    return sorted(merged, key=lambda r: (r["cycle"], r["at"] or "", EVENT_TYPES.index(r["type"])))
