"""Publish and verify cycles/<n>/changes.md for a continuous task's closing cycle.

Public: publish_changes. Called inside the cycle's tree lock; only continuous tasks from cycle 2 have one.
"""

from pathlib import Path

from ..gleaner import SubmissionError
from ..research import render_changes
from ..workspace import ResultConflict, write_changes
from .handoff import previous_refs

CONFLICT = "change_report_conflict"


def publish_changes(directory: Path, task: dict, state: dict, decision: dict, report: dict, *, closed: bool):
    """Return {path, sha256} of the verified changes file, or None when this cycle has none.

    The file is written after report.md and before the cycle is closed; a closed cycle only verifies.
    """
    number = state["cycle"]
    if task["schedule"]["mode"] != "continuous" or number < 2:
        return None
    previous = previous_refs(directory, number - 1)
    old_path = previous["decision"]["path"].replace("decision.json", "decision.md")  # the readable form
    root = state["nodes"][state["tree"]["root_node_id"]]
    origin = state.get("origin") or {}
    side = {"cycle": number - 1, "slice_id": old_path.split("/")[3], "decision": previous["answer"],
            "report": previous["report"], "decision_path": old_path}
    now = {"cycle": number, "slice_id": root["slice_id"], "decision": decision, "report": report,
           "decision_path": f"cycles/{number}/slices/{root['slice_id']}/decision.md"}
    text = render_changes(side, now, origin.get("material"))
    try:
        digest = write_changes(directory, text, verify_only=closed, cycle=number)
    except (ResultConflict, FileNotFoundError) as exc:
        raise SubmissionError(f"The changes file of cycle {number} differs or is missing.", code=CONFLICT) from exc
    record = {"path": f"cycles/{number}/changes.md", "sha256": digest}
    if closed and state["single_cycle"].get("changes") != record:
        raise SubmissionError("The closed changes file differs from its record.", code=CONFLICT)
    return record
