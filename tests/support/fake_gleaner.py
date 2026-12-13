#!/usr/bin/env python3
"""Persist enqueue keys and fixture statuses; log calls; inject faults from faults.json.

faults.json is a list of {"command": "enqueue"|"status", "kind": ..., "slice": id?, "skip": n?, "times": n?}.
Kinds: fail_before_store and conflict (enqueue), lost_response (enqueue, stored then no
answer), fail (status), omit (status, hides the row of "slice"). scheduler.json is merged
into the status response; status/<slice-id> rows may carry attempts, retry_at, and so on.
A key is deepalpha:<task>:<cycle>:<slice>; the lock checked is that of (task, cycle) (status: LOCK_TASK
and LOCK_CYCLE, default 1).
"""

import fcntl
import json
import os
from pathlib import Path
import sys


class Exit(Exception):
    def __init__(self, code, payload=None):
        self.code, self.payload = code, payload


def assert_locked(root, task, cycle="1"):
    if cycle == "auto":  # a run that crosses cycles: the lock checked is the published cycle's
        cycle = str(json.loads((root / "data/tasks" / task / "ops.json").read_text())["current_cycle"])
    with (root / "data/tasks" / task / "cycles" / cycle / ".submit.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise ValueError("Cycle lock is free")


def log(root, **entry):
    with (root / "calls.jsonl").open("a") as stream:
        stream.write(json.dumps(entry) + "\n")


def take_fault(root, command, sid=None):
    """Return the first matching fault with remaining uses and count this use."""
    path = root / "faults.json"
    if not path.exists():
        return None
    faults = json.loads(path.read_text())
    for fault in faults:
        if fault["command"] != command or fault.get("slice") not in (None, sid):
            continue
        if fault["kind"] == "omit" and command == "status":
            continue  # applied per row, not per call
        if fault.get("seen", 0) < fault.get("skip", 0):
            fault["seen"] = fault.get("seen", 0) + 1
            path.write_text(json.dumps(faults))
            continue
        if "times" in fault and fault.get("used", 0) >= fault["times"]:
            continue
        fault["used"] = fault.get("used", 0) + 1
        path.write_text(json.dumps(faults))
        return fault["kind"]
    return None


def conflict(key):
    error = {"code": "idempotency_conflict", "message": f"Conflicting replay of {key}"}
    return Exit(4, {"schema": 1, "ok": False, "command": "enqueue", "error": error})


def run(root, command):
    queue = root / "queue.json"
    jobs = json.loads(queue.read_text()) if queue.exists() else {}
    if command == "enqueue":
        request = json.loads(Path(sys.argv[5]).read_text())
        key = request["idempotency_key"]
        assert_locked(root, key.split(":")[1], key.split(":")[2])
        fault = take_fault(root, "enqueue", key.split(":")[-1])
        duplicate = key in jobs
        if fault == "fail_before_store":
            log(root, command="enqueue", key=key, result="failed")
            raise Exit(1)
        if fault == "conflict" or (duplicate and jobs[key] != request):
            log(root, command="enqueue", key=key, result="conflict")
            raise conflict(key)
        jobs[key] = request
        queue.write_text(json.dumps(jobs))
        log(root, command="enqueue", key=key, result="duplicate" if duplicate else "stored")
        if fault == "lost_response":
            raise Exit(1)
        if os.environ.get("STOP_AFTER") == "accepted":
            sys.exit(93)
        return {"duplicate": duplicate, "task_id": key.split(":")[-1].replace("-", ""),
                "project_id": request["project_id"], "workload": "document-synthesis v1"}
    assert command == "status"
    if os.environ["LOCK_TASK"] != "*":  # "*": a dispatch call that queries several tasks
        assert_locked(root, os.environ["LOCK_TASK"], os.environ.get("LOCK_CYCLE", "1"))
    if take_fault(root, "status") == "fail":
        log(root, command="status", result="failed")
        raise Exit(1)
    log(root, command="status", result="ok")
    faults = json.loads((root / "faults.json").read_text()) if (root / "faults.json").exists() else []
    omitted = {f.get("slice") for f in faults if f["command"] == "status" and f["kind"] == "omit"}
    rows = []
    for key, request in jobs.items():
        _, task, _, sid = key.split(":")
        if sid in omitted:
            continue
        path = root / "status" / sid
        status = json.loads(path.read_text()) if path.exists() else {"state": "queued", "checkpoint_revision": 0}
        rows.append({**status, "task_id": sid.replace("-", ""), "workload": "document-synthesis v1",
                     "project_id": request["project_id"]})
    scheduler = root / "scheduler.json"
    return {**(json.loads(scheduler.read_text()) if scheduler.exists() else {}), "tasks": {"list": rows}}


if __name__ == "__main__":
    root = Path(sys.argv[2]).parent
    with (root / "queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        command = sys.argv[4]
        try:
            print(json.dumps({"schema": 1, "ok": True, "command": command, **run(root, command)}))
        except Exit as stop:
            if stop.payload:
                print(json.dumps(stop.payload))
            sys.exit(stop.code)
