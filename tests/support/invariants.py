"""Check the recovery invariants INV-1..INV-7 of docs/recovery_scale_v01.md on a finished task.

`violations(root, directory, final=..., reference=...)` returns readable strings (empty when all hold);
`reference_of(root, directory)` captures the tree shape and normalized report of an unstopped run.
"""

import hashlib
import json
from pathlib import Path
import re

TERMINAL = {"answered", "stopped", "failed", "abandoned", "stalled"}
UUID_TEXT = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _json(path):
    return json.loads(Path(path).read_text())


def _sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


class Task:
    """Read-only view of one task directory and the fake Gleaner root beside it."""

    def __init__(self, root, directory):
        self.root, self.directory = Path(root), Path(directory)
        self.cycle = self.directory / "cycles/1"
        self.state = _json(self.cycle / "state.json")
        self.root_id = self.state["tree"]["root_node_id"]
        queue = self.root / "queue.json"
        self.queue = _json(queue) if queue.exists() else {}
        calls = self.root / "calls.jsonl"
        self.calls = [json.loads(line) for line in calls.read_text().splitlines()] if calls.exists() else []

    def submission_path(self, sid):
        return self.cycle / "submission.json" if sid == self.root_id else self.cycle / "slices" / sid / "submission.json"

    def collection_path(self, sid):
        return self.cycle / "collection.json" if sid == self.root_id else self.cycle / "slices" / sid / "collection.json"

    def slice_file(self, sid, name):
        return self.cycle / "slices" / sid / name


def _inv1(task, out):
    registered = {s["idempotency_key"]: s for s in task.state["slices"] if s.get("gleaner_task_id")}
    if len(registered) != sum(bool(s.get("gleaner_task_id")) for s in task.state["slices"]):
        out.append("INV-1 registered slices share an idempotency key")
    if set(registered) != set(task.queue):
        out.append(f"INV-1 queue keys {sorted(task.queue)} differ from registered slice keys {sorted(registered)}")
    stored = [c["key"] for c in task.calls if c.get("command") == "enqueue" and c.get("result") == "stored"]
    if set(stored) != set(task.queue):
        out.append("INV-1 stored log keys differ from the queue")
    for key in set(task.queue) | set(registered) | set(stored):
        if stored.count(key) != 1:
            out.append(f"INV-1 key {key} was newly stored {stored.count(key)} times")
    for key, entry in registered.items():
        if entry["gleaner_task_id"] != key.split(":")[-1].replace("-", ""):
            out.append(f"INV-1 slice {entry['slice_id']} has external id {entry['gleaner_task_id']} for key {key}")


def _decision_action(task, entry, applied):
    if entry["slice_id"] not in applied:
        return None
    return _json(task.slice_file(entry["slice_id"], "decision.json"))["decision"]["action"]


def _inv2(task, out):
    state = task.state
    applied = set(state["applied_decisions"])
    digests = {d for n in state["nodes"].values() for d in n.get("digests", [])}
    by_key = {}
    for entry in state["slices"]:
        by_key.setdefault((entry["node_id"], entry["round"], entry["attempt"]), []).append(entry["slice_id"])
    for key, ids in by_key.items():
        if len(ids) != 1:
            out.append(f"INV-2 node/round/attempt {key} has {len(ids)} slices")
    for node_id, node in state["nodes"].items():
        if node["kind"] == "acquire":
            continue  # acquire nodes have no slices; see _inv_acquire
        rounds = sorted({r for n, r, _ in by_key if n == node_id})
        if not rounds and node["status"] in ("abandoned", "pending", "stalled"):
            continue  # never prepared
        if rounds != list(range(1, len(rounds) + 1)) or not rounds:
            out.append(f"INV-2 node {node_id} rounds {rounds} are not 1..n")
            continue
        for r in rounds:
            attempts = sorted(a for n, rr, a in by_key if n == node_id and rr == r)
            if attempts not in ([1], [1, 2]):
                out.append(f"INV-2 node {node_id} round {r} attempts {attempts}")
        if node_id in digests and rounds != [1]:
            out.append(f"INV-2 digest node {node_id} has rounds {rounds}")
        if node["kind"] != "thought":
            continue
        for r in rounds:
            accepted = [e for e in state["slices"] if e["node_id"] == node_id and e["round"] == r
                        and e["slice_id"] in applied]
            spawned = bool(accepted) and _decision_action(task, accepted[0], applied) == "spawn"
            if r + 1 in rounds and not spawned:
                out.append(f"INV-2 node {node_id} has round {r + 1} without an accepted spawn in round {r}")
            if spawned and r + 1 not in rounds and node["status"] != "stalled":
                out.append(f"INV-2 node {node_id} accepted spawn in round {r} but has no round {r + 1}")


def _inv3(task, out, final):
    state = task.state
    applied = set(state["applied_decisions"])
    for node_id, node in state["nodes"].items():
        if node["status"] not in TERMINAL:
            if final == "normal":
                out.append(f"INV-3 node {node_id} is {node['status']} after a normal finish")
            continue
        path = task.directory / (node["result_path"] or "missing")
        if not node["result_path"] or not path.is_file() or _sha(path) != node["result_sha256"]:
            out.append(f"INV-3 node {node_id} lost or changed its result {node['result_path']}")
    for entry in state["slices"]:
        sid = entry["slice_id"]
        if entry["status"] != "completed":
            continue
        collection = task.collection_path(sid)
        if not collection.is_file() or not _json(collection).get("artifact", {}).get("sha256"):
            out.append(f"INV-3 completed slice {sid} has no artifact hash")
        if entry["kind"] == "thought" and sid not in applied and state["nodes"].get(entry["node_id"], {}).get("status") != "stalled":
            out.append(f"INV-3 completed thought {sid} was never applied")
    for sid in applied:
        entry = next((e for e in state["slices"] if e["slice_id"] == sid), None)
        if entry is None:
            out.append(f"INV-3 applied decision {sid} has no slice")
            continue
        if _decision_action(task, entry, applied) != "spawn":
            continue
        planned = {c["slice_id"] for c in _json(task.slice_file(sid, "next.json"))["children"]}
        parent = state["nodes"].get(entry["node_id"], {"children": []})
        linked = {n for n, node in state["nodes"].items()
                  if node["parent_slice_id"] == sid and "digest_of" not in node}
        listed = {c for c in parent["children"] if state["nodes"].get(c, {}).get("parent_round") == entry["round"]}
        if planned != linked or planned != listed:
            out.append(f"INV-3 spawn {sid} planned {len(planned)} children, nodes link {len(linked)}, parent lists {len(listed)}")


def _inv4(task, out):
    cycles = sorted(p.name for p in (task.directory / "cycles").iterdir())
    if cycles != ["1"]:
        out.append(f"INV-4 cycles are {cycles}")
    single = task.state.get("single_cycle")
    reports = list((task.directory / "cycles").rglob("report.md"))
    if single is None:
        return
    if single["status"] != "closed" or reports != [task.cycle / "report.md"]:
        out.append(f"INV-4 single cycle is {single['status']} with {len(reports)} reports")
    elif _sha(reports[0]) != (single.get("report") or {}).get("sha256"):
        out.append("INV-4 report.md differs from single_cycle.report.sha256")


def _inv5(task, out):
    known = {s["slice_id"] for s in task.state["slices"]} | set(task.state["nodes"])
    slices = task.cycle / "slices"
    for path in sorted(slices.iterdir()) if slices.is_dir() else ():
        record = path / "submission.json"
        if path.name not in known and record.is_file() and _json(record)["idempotency_key"] in task.queue:
            out.append(f"INV-5 orphan slice {path.name} has a queued key")


def _inv7(task, out):
    for entry in task.state["slices"]:
        path = task.submission_path(entry["slice_id"])
        saved = _json(path).get("gleaner_task_id") if path.exists() else None
        if saved != entry.get("gleaner_task_id"):
            out.append(f"INV-7 slice {entry['slice_id']} submission.json has {saved}, state has {entry['gleaner_task_id']}")


def _inv_acquire(task, out):
    """INV-A1..A3: no stray fetch directory, no duplicate node/attempt, retrieved fetches have matching hashes."""
    fetches = task.state.get("fetches", [])
    ids = [f["fetch_id"] for f in fetches]
    base = task.cycle / "fetches"
    for path in sorted(base.iterdir()) if base.is_dir() else ():
        if path.name not in ids:
            out.append(f"INV-A1 fetch directory {path.name} is absent from the state")
    if len(set(ids)) != len(ids):
        out.append("INV-A2 a fetch ID is recorded twice")
    pairs = [(f["node_id"], f["attempt"]) for f in fetches]
    if len(set(pairs)) != len(pairs):
        out.append("INV-A2 a node/attempt pair is recorded twice")
    for node_id, node in task.state["nodes"].items():
        if node["kind"] == "acquire" and (node["fetch_id"] not in ids and node["status"] != "pending"):
            out.append(f"INV-A2 acquire node {node_id} points at an unrecorded fetch")
    for f in fetches:
        directory = base / f["fetch_id"]
        if f["status"] != "retrieved":
            continue
        fetch_json = directory / "fetch.json"
        if not fetch_json.is_file() or _sha(fetch_json) != f["fetch_sha256"]:
            out.append(f"INV-A3 fetch {f['fetch_id']} fetch.json differs from fetch_sha256")
            continue
        record = _json(fetch_json)
        for name, key in (("body.bin", "body_sha256"), ("text.md", "text_sha256")):
            if not (directory / name).is_file() or _sha(directory / name) != record[key]:
                out.append(f"INV-A3 fetch {f['fetch_id']} {name} differs from {key}")


def acquire_violations(root, directory):
    """INV-A1..A3 and the result files of terminal nodes, for a task that is still running."""
    task, out = Task(root, directory), []
    _inv_acquire(task, out)
    for node_id, node in task.state["nodes"].items():
        if node["kind"] == "acquire" and node["status"] in ("answered", "failed") and node["result_sha256"]:
            path = task.directory / node["result_path"]
            if not path.is_file() or _sha(path) != node["result_sha256"]:
                out.append(f"INV-A3 acquire node {node_id} lost or changed its result")
    return out


def shape(state):
    """The tree without node IDs: question, kind, status, rounds, attempts, then the children."""
    def walk(node_id):
        node = state["nodes"][node_id]
        return [node["question"], node["kind"], node["status"], node["round"],
                sorted((e["round"], e["attempt"]) for e in state["slices"] if e["node_id"] == node_id),
                [walk(child) for child in [*node["children"], *node.get("digests", [])] if child in state["nodes"]]]
    return walk(state["tree"]["root_node_id"])


def normalized(text):
    """Replace every UUID by its order of first appearance."""
    seen = {}
    return UUID_TEXT.sub(lambda m: f"<id{seen.setdefault(m.group(0), len(seen))}>", text)


def reference_of(root, directory):
    task = Task(root, directory)
    report = task.cycle / "report.md"
    return {"shape": shape(task.state), "report": normalized(report.read_text()) if report.exists() else None}


def violations(root, directory, final="normal", reference=None):
    """Return the broken invariants for a normal or abnormal (failed/stalled tree) end."""
    task, out = Task(root, directory), []
    for check in (_inv1, _inv5, _inv7, _inv_acquire):
        check(task, out)
    _inv2(task, out)
    _inv3(task, out, final)
    if final == "normal":
        _inv4(task, out)
        if reference is not None:
            if shape(task.state) != reference["shape"]:
                out.append("INV-6 tree shape differs from the reference")
            report = task.cycle / "report.md"
            if reference["report"] is not None and (not report.exists() or normalized(report.read_text()) != reference["report"]):
                out.append("INV-6 report.md differs from the reference")
    else:
        single = task.state.get("single_cycle")
        if list((task.directory / "cycles").rglob("report.md")) or (single and single["status"] != "active"):
            out.append("abnormal end must have no report.md and an active single_cycle")
    return out
