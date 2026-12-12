#!/usr/bin/env python3
"""Persist enqueue keys and fixture statuses, optionally lose an accepted response."""

import fcntl
import json
import os
from pathlib import Path
import sys


def assert_locked(root, task):
    with (root / "data/tasks" / task / "cycles/1/.submit.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            pass
        else:
            raise ValueError("Cycle lock is free")


def run(root, command):
    queue = root / "queue.json"
    jobs = json.loads(queue.read_text()) if queue.exists() else {}
    if command == "enqueue":
        request = json.loads(Path(sys.argv[5]).read_text())
        key = request["idempotency_key"]
        assert_locked(root, key.split(":")[1])
        duplicate = key in jobs
        if duplicate and jobs[key] != request:
            raise ValueError("Conflicting replay")
        jobs[key] = request
        queue.write_text(json.dumps(jobs))
        if os.environ.get("STOP_AFTER") == "accepted":
            sys.exit(93)
        return {"duplicate": duplicate, "task_id": key.split(":")[-1].replace("-", ""),
                "project_id": request["project_id"], "workload": "document-synthesis v1"}
    assert command == "status"
    assert_locked(root, os.environ["LOCK_TASK"])
    rows = []
    for key, request in jobs.items():
        _, task, _, sid = key.split(":")
        path = root / "status" / sid
        status = json.loads(path.read_text()) if path.exists() else {"state": "queued", "checkpoint_revision": 0}
        rows.append({**status, "task_id": sid.replace("-", ""), "workload": "document-synthesis v1",
                     "project_id": request["project_id"]})
    return {"tasks": {"list": rows}}


if __name__ == "__main__":
    root = Path(sys.argv[2]).parent
    with (root / "queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        command = sys.argv[4]
        print(json.dumps({"schema": 1, "ok": True, "command": command, **run(root, command)}))
