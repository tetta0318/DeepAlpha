"""Decide how a counted cycle ends from its final root decision and record the outcome.

Public: classify, outcome_record. Pure apart from hashing task files; never takes a lock.
"""

from datetime import datetime, timezone
import hashlib
from pathlib import Path


def classify(decision: dict, number: int, max_cycles: int) -> tuple[str, str]:
    """Return (task status, reason) for a terminal root decision, by the design table.

    A continuous task (``max_cycles`` None) always waits for review after one report.
    """
    if max_cycles is None:
        return "waiting_review", "review_scheduled"
    if decision["action"] == "stop":
        return "closed", "limited"
    if not decision["open_questions"]:
        return "closed", "sufficient"
    return ("next_cycle", "questions_remain") if number < max_cycles else ("closed", "cycle_limit")


def _ref(directory: Path, path: str) -> dict:
    return {"path": path, "sha256": hashlib.sha256((directory / path).read_bytes()).hexdigest()}


def outcome_record(directory: Path, state: dict, decision: dict, report: dict, max_cycles: int | None,
                   closed_at: str | None = None, changes: dict | None = None) -> dict:
    """Return the outcome saved with the closed state: reason, judged slice, references and time."""
    number = state["cycle"]
    root = state["nodes"][state["tree"]["root_node_id"]]
    status, reason = classify(decision, number, max_cycles)
    base = f"cycles/{number}/slices/{root['slice_id']}"
    origin = state.get("origin")
    record = {
        "task_status": status, "reason": reason, "slice_id": root["slice_id"], "report": dict(report),
        "decision": _ref(directory, f"{base}/decision.json"),
        "result": {"path": root["result_path"], "sha256": root["result_sha256"]},
        "closed_at": closed_at or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "handed_from": origin["previous"] if origin else None,
    }
    if changes:
        record["changes"] = dict(changes)
    return record
