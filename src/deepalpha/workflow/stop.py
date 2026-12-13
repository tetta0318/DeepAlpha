"""Stop a task for good (stop.json) and query the already registered work afterwards (drain.json).

Public: STOPPED, stop_task, drain_task, stopped_result. stop takes .ops.lock, then the current cycle lock, so a
round that is already running ends first; every entry point checks stop.json before it registers or applies.
"""

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from ..failpoint import failpoint
from ..gleaner import GleanerError, SubmissionError, document_statuses
from ..workspace import (
    InitialSubmission, InvalidTaskRecord, attempted_keys, load_drain, load_ops, load_stop, load_task, lock_ops,
    lock_tree, new_ops, publish_stop, refresh_context, save_drain, save_ops, task_directory,
)
from .events import sync_events
from .kinds import unsupported_reason
from .review import format_utc, utc_now

STOPPED = "task_stopped"
_TERMINAL = ("succeeded", "failed", "cancelled", "expired")


def stopped_result(directory, task_id) -> dict | None:
    """Return the result of an entry that meets a stopped task, or None when the task runs."""
    record = load_stop(directory)
    if record is None:
        return None
    return {"task_id": task_id, "status": "stopped", "cycle": record["cycle"], "reason": "user_stopped", "steps": 0}


def _inventory(directory, cycle) -> dict:
    """List the slices of ``cycle`` as prepared (never sent), registered (confirmed ID) or unknown (may be sent)."""
    workspace = InitialSubmission(directory, cycle=cycle)
    root = workspace.load()
    attempts = attempted_keys(directory)
    found = {"prepared": [], "registered": [], "unknown": []}
    if root is None:
        return found
    items = [(root["slice_id"], root["idempotency_key"], root.get("gleaner_task_id"))]
    for entry in workspace.cycle_state().get("slices", ()):
        if entry["slice_id"] == root["slice_id"] or not entry.get("idempotency_key"):
            continue
        saved = InitialSubmission(directory, entry["slice_id"], cycle).load() or {}
        items.append((entry["slice_id"], entry["idempotency_key"], saved.get("gleaner_task_id") or entry.get("gleaner_task_id")))
    for slice_id, key, external in items:
        if external:
            found["registered"].append({"slice_id": slice_id, "key": key, "gleaner_task_id": external})
        else:
            found["unknown" if (cycle, key) in attempts else "prepared"].append({"slice_id": slice_id, "key": key})
    return found


def _latest_report(directory, ops) -> dict | None:
    number = None if ops is None else ops["last_closed_cycle"]
    if number is None:
        return None
    report = InitialSubmission(directory, cycle=number).cycle_state()["single_cycle"]["report"]
    return {"cycle": number, "path": report["path"], "sha256": report["sha256"]}


def _closed(task_id, directory, ops, number, state) -> dict:
    report = state["single_cycle"]["report"]
    return {"task_id": task_id, "status": "closed", "cycle": number, "reason": (ops or {}).get("reason"),
            "report": report["path"], "report_sha256": report["sha256"], "kind": report["kind"]}


def stop_task(data_dir, task_id: str, *, clock: Callable[[], datetime] = utc_now) -> dict:
    """Stop the task; return the stop record (the first one again on a repeat), or the closed result of a closed task."""
    task = load_task(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    reason = unsupported_reason(directory, task)
    if reason is not None:
        raise SubmissionError(f"The task cannot be stopped: {reason}.", code=reason)
    with lock_ops(directory):
        ops = load_ops(directory)
        record = load_stop(directory)
        if record is None:
            number = 1 if ops is None else ops["current_cycle"]
            state = InitialSubmission(directory, cycle=number).cycle_state()
            if ops is not None and "outcome" in state and (ops["last_closed_cycle"] or 0) < number:
                # the cycle closed but the run had not moved the task yet: its report counts
                ops.update(status=state["outcome"]["task_status"], reason=state["outcome"]["reason"],
                           last_closed_cycle=number)
                save_ops(directory, ops)
                refresh_context(directory)
                sync_events(directory, task_id)  # the closed report is notified whether or not the stop follows
            if (ops or {}).get("status") == "closed" or (
                    ops is None and state.get("single_cycle", {}).get("status") == "closed"):
                last = number if ops is None else ops["last_closed_cycle"]
                return _closed(task_id, directory, ops, last, InitialSubmission(directory, cycle=last).cycle_state())
            with lock_tree(directory, number):  # waits for a round that is already running
                record = publish_stop(directory, {
                    "version": 1, "task_id": task_id, "reason": "user_stopped", "stopped_at": format_utc(clock()),
                    "cycle": number, "previous_status": None if ops is None else ops["status"],
                    "report": _latest_report(directory, ops), **_inventory(directory, number)})
            failpoint("stop.recorded")
        managed = ops is not None
        ops = ops or new_ops(record["cycle"], "stopped")
        if ops["status"] != "stopped" or ops["reason"] != "user_stopped":
            ops.update(status="stopped", reason="user_stopped")
            save_ops(directory, ops)
        if managed:
            refresh_context(directory)
        sync_events(directory, task_id)
        return record


def _row(item, state) -> dict:
    return {**item, "state": state}


def drain_task(data_dir, task_id: str, *, command: str = "gleaner") -> dict:
    """Ask Gleaner once about the registered IDs of a stopped task and keep the states in drain.json.

    Nothing is resubmitted, applied or closed; the unknown submissions stay listed with their keys. A failed
    query raises and leaves the saved result as it was; an ID the answer does not identify is listed in ``errors``.
    """
    load_task(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    stop = load_stop(directory)
    if stop is None:
        raise SubmissionError("The task is not stopped.", code="task_not_stopped")
    saved = load_drain(directory) or {"terminal": [], "outstanding": []}
    done = {row["gleaner_task_id"]: row for row in saved["terminal"]}
    wanted = [item for item in stop["registered"] if item["gleaner_task_id"] not in done]
    answers, errors = {}, []
    if wanted:
        root = InitialSubmission(directory, cycle=stop["cycle"]).load()
        if root is None:
            raise InvalidTaskRecord("The stopped task has no root record to query with.")
        with lock_tree(directory, stop["cycle"]):
            answers = document_statuses(command, Path(root["gleaner_config"]), root["gleaner_config_sha256"],
                                        root["submission"]["project_id"],
                                        [item["gleaner_task_id"] for item in wanted])["tasks"]
    previous = {row["gleaner_task_id"]: row for row in saved["outstanding"]}
    outstanding, terminal = [], list(done.values())
    for item in wanted:
        answer = answers[item["gleaner_task_id"]]
        if isinstance(answer, GleanerError):
            errors.append({"gleaner_task_id": item["gleaner_task_id"], "code": answer.code, "message": str(answer)})
            outstanding.append(previous.get(item["gleaner_task_id"], _row(item, None)))
        elif answer["gleaner_state"] in _TERMINAL:
            terminal.append(_row(item, answer["gleaner_state"]))
        else:
            outstanding.append(_row(item, answer["gleaner_state"]))
    result = {"version": 1, "task_id": task_id, "outstanding": outstanding, "terminal": terminal,
              "unknown": stop["unknown"], "errors": errors}
    save_drain(directory, {**result, "queried_at": format_utc(utc_now())})
    return result
