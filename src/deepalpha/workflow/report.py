"""Resolve final evidence and close one terminal single cycle under its workspace lock."""

from pathlib import Path

from ..failpoint import failpoint
from ..gleaner import SubmissionError
from ..research import render_decision_record, render_report
from ..workspace import (
    InitialSubmission, InvalidTaskRecord, is_stopped, load_state, load_task, lock_tree, regenerate_index,
    save_state, task_directory, write_report,
)
from .changes import publish_changes
from .review import format_utc
from .outcome import outcome_record
from .evidence import evidence_attachments
from .report_acquired import acquired_view, page_labels, verify_records


def _root_decision(workspace, state, root):
    sid = root["slice_id"]
    if sid not in state["applied_decisions"]:
        raise InvalidTaskRecord("The terminal root has no applied decision.")
    spec = workspace.read_slice_file(sid, "spec.json")
    plan = workspace.read_slice_file(sid, "next.json")
    decision = workspace.read_slice_file(sid, "decision.json")["decision"]
    action = "answer" if root["status"] == "answered" else "stop"
    if decision["action"] != action or plan["action"] != action:
        raise InvalidTaskRecord("The final decision differs from the root state.")
    if workspace.read_slice_file(sid, "decision.md") != render_decision_record(spec, decision, plan):
        raise InvalidTaskRecord("The final decision.md differs from the accepted decision.")
    return decision


def _evidence(workspace, state, labels, decision):
    number = state["cycle"]
    attachments = labels
    nodes = state["nodes"]
    results = {n["result_path"]: n for n in nodes.values() if n["result_path"]}
    questions = {path: n["question"] for path, n in results.items()}
    for entry in state["slices"]:
        path = f"cycles/{number}/slices/{entry['slice_id']}/decision.md"
        questions[path] = nodes[entry["node_id"]]["question"]

    rows = []
    for item in decision["evidence"]:
        source = item["source"]
        links = []
        reached = list(evidence_attachments(workspace.directory, state, [source]))
        if reached and source not in attachments:
            links.append((questions[source], source))
        for path in reached:
            links.append((attachments[path], path))
        for _, path in links:
            if not workspace.input_file(path).is_file():
                raise InvalidTaskRecord(f"Missing report evidence: {path}")
        status = results[source]["status"] if source in results else None
        rows.append({"note": item["note"], "links": links, "status": status})
    return rows


def close_cycle(data_dir: Path, task_id: str, cycle: int = 1, clock=None) -> dict:
    """Return {path, sha256, kind} for a verified report, including on repeated calls.

    ``clock`` (continuous tasks) gives the closing time stored in the outcome; the system time by default.
    """
    task = load_task(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    number = cycle
    with lock_tree(directory, number):
        state = load_state(directory, number)
        cycle = state.get("single_cycle", {})
        if cycle.get("version") not in (1, 2) or cycle.get("status") not in {"active", "closed"}:
            raise InvalidTaskRecord("Expected a reserved single cycle.")
        if cycle["status"] != "closed" and is_stopped(directory):  # a stop makes no report, not even a late one
            raise SubmissionError("The task is stopped.", code="task_stopped")
        tree = state["tree"]
        root = state["nodes"][tree["root_node_id"]]
        status = tree["status"]
        if status not in {"answered", "stopped"} or status != root["status"]:
            raise InvalidTaskRecord(f"Cannot close tree in state {status}: {tree['reason']}")
        workspace = InitialSubmission(directory, cycle=number)
        version2 = cycle["version"] == 2
        fetches = verify_records(directory, state) if version2 else {}  # before anything is written
        decision = _root_decision(workspace, state, root)
        labels = {item["path"]: item["name"] for item in task["attachments"]}
        material = (state.get("origin") or {}).get("material")
        if material:  # the review source of this cycle is an original like an attachment
            labels[material["path"]] = f"見直しの新資料: {material.get('name') or 'review-source.md'}"
        if version2:
            labels.update(page_labels(state, fetches))
        rows = _evidence(workspace, state, labels, decision)
        if status == "answered" and not any(row["links"] for row in rows):
            raise InvalidTaskRecord("cycle_evidence_unreachable")
        decision_path = f"cycles/{number}/slices/{root['slice_id']}/decision.md"
        acquired = acquired_view(directory, state, decision, fetches, labels) if version2 else None
        text = render_report(task, decision, rows, decision_path, acquired, number, material)
        closed = cycle["status"] == "closed"
        digest = write_report(directory, text, verify_only=closed, cycle=number)
        failpoint("report.written")
        report = {"path": f"cycles/{number}/report.md", "sha256": digest,
                  "kind": "answered" if status == "answered" else "limited"}
        changes = publish_changes(directory, task, state, decision, report, closed=closed)  # after the report
        if closed:
            if cycle["report"] != report:
                raise InvalidTaskRecord("The closed report differs from its record.")
        else:
            cycle.update(status="closed", report=report, **({"changes": changes} if changes else {}))
            if task["schedule"]["mode"] in ("count", "continuous"):  # saved with the closing, in one replacement
                closed_at = format_utc(clock()) if clock else None
                state["outcome"] = outcome_record(directory, state, decision, report, task["schedule"]["max_cycles"],
                                                  closed_at, changes)
            save_state(directory, state)
            failpoint("report.closed")
        regenerate_index(directory, state)
        return report
