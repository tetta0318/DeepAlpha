"""Verify a closed cycle and prepare the next cycle's handoff and origin record.

Public: previous_refs, prepare_cycle_inputs, verify_origin. Writes only under the next cycle's lock.
"""

import hashlib
from pathlib import Path

from ..gleaner import SubmissionError
from ..research import HandoffTooLarge, render_handoff
from ..workspace import InitialSubmission, InvalidTaskRecord, load_task, lock_tree, open_cycle_state, save_state
from ..workspace import task_directory

_INVALID = "previous_cycle_invalid"


def _ref(directory, path):
    return {"path": path, "sha256": hashlib.sha256((directory / path).read_bytes()).hexdigest()}


def previous_refs(directory: Path, number: int) -> dict:
    """Return the verified report, final decision and result refs of closed cycle ``number``."""
    try:
        workspace = InitialSubmission(directory, cycle=number)
        state = workspace.cycle_state()
        single = state["single_cycle"]
        report = single["report"]
        root = state["nodes"][state["tree"]["root_node_id"]]
        sid = root["slice_id"]
        if (single["status"] != "closed" or report["path"] != f"cycles/{number}/report.md"
                or _ref(directory, report["path"])["sha256"] != report["sha256"]
                or root["status"] not in ("answered", "stopped") or sid not in state["applied_decisions"]):
            raise ValueError("The cycle is not closed with a verified report and applied root decision.")
        action = "answer" if root["status"] == "answered" else "stop"
        decision = workspace.read_slice_file(sid, "decision.json")["decision"]
        if decision["action"] != action or workspace.read_slice_file(sid, "next.json")["action"] != action:
            raise ValueError("The final decision differs from the root state.")
        for applied in state["applied_decisions"]:
            workspace.slice_file(applied, "next.json").read_bytes()
            workspace.slice_file(applied, "decision.json").read_bytes()
        base = f"cycles/{number}/slices/{sid}"
        result = _ref(directory, root["result_path"])
        if result["sha256"] != root["result_sha256"]:
            raise ValueError("The root result differs from its record.")
        return {"cycle": number, "slice_id": sid, "report": {**report}, "decision": _ref(directory, f"{base}/decision.json"),
                "result": result, "answer": decision}
    except (OSError, ValueError, KeyError, TypeError, InvalidTaskRecord) as exc:
        raise SubmissionError(f"The previous cycle {number} is not a verified closed cycle: {exc}", code=_INVALID) from exc


def _origin(refs, root_slice_id, number, handoff):
    previous = {key: value for key, value in refs.items() if key != "answer"}
    return {"cycle": number, "root_slice_id": root_slice_id, "trigger": "count", "previous": previous,
            "handoff": handoff, "material": None}


def prepare_cycle_inputs(data_dir: Path, task_id: str, cycle: int, root_slice_id: str) -> dict:
    """Write handoff.md and the origin of cycle ``cycle`` (idempotent); return the origin."""
    if cycle < 2 or load_task(data_dir, task_id)["schedule"]["mode"] != "count":
        raise SubmissionError("Only a counted task has a cycle after the first.")
    directory = task_directory(data_dir, task_id)
    refs = previous_refs(directory, cycle - 1)
    try:
        text = render_handoff(cycle=cycle - 1, report=refs["report"], decision_ref=refs["decision"],
                              decision=refs["answer"])
    except HandoffTooLarge as exc:
        raise SubmissionError(str(exc), code="handoff_too_large") from exc
    data = text.encode("utf-8")
    path = f"cycles/{cycle}/slices/{root_slice_id}/handoff.md"
    origin = _origin(refs, root_slice_id, cycle, {"path": path, "sha256": hashlib.sha256(data).hexdigest(),
                                                  "bytes": len(data)})
    open_cycle_state(directory, cycle)
    with lock_tree(directory, cycle):
        workspace = InitialSubmission(directory, cycle=cycle)
        try:
            workspace.write_slice_file(root_slice_id, "handoff.md", text, immutable=True)
        except InvalidTaskRecord as exc:
            raise SubmissionError(str(exc), code="cycle_transition_conflict") from exc
        state = workspace.cycle_state()
        if "origin" in state:
            if state["origin"] != origin:
                raise SubmissionError("The saved cycle origin differs.", code="cycle_transition_conflict")
        else:
            state["origin"] = origin
            save_state(directory, state)
    return origin


def verify_origin(directory: Path, origin: dict) -> None:
    """Recheck the previous cycle and the handoff bytes against ``origin`` (before any Gleaner call)."""
    refs = previous_refs(directory, origin["cycle"] - 1)
    handoff = origin["handoff"]
    try:
        data = (directory / handoff["path"]).read_bytes()
    except OSError as exc:
        raise SubmissionError("The handoff is missing.", code=_INVALID) from exc
    if (_origin(refs, origin["root_slice_id"], origin["cycle"], handoff)["previous"] != origin["previous"]
            or hashlib.sha256(data).hexdigest() != handoff["sha256"] or len(data) != handoff["bytes"]):
        raise SubmissionError("The previous cycle or its handoff changed.", code=_INVALID)
