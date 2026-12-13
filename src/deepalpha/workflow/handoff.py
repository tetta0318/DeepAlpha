"""Verify a closed cycle and prepare the next cycle's handoff and origin record.

Public: previous_refs, prepare_cycle_inputs, verify_origin. Writes only under the next cycle's lock.
"""

import hashlib
from pathlib import Path

from ..gleaner import SubmissionError
from ..research import HandoffTooLarge, render_handoff
from ..workspace import InitialSubmission, InvalidTaskRecord, load_task, lock_tree, open_cycle_state, save_state
from ..workspace import ReviewError, read_probe, read_stored, task_directory

_INVALID = "previous_cycle_invalid"
MAX_CHANGED = 20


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


def _origin(refs, root_slice_id, number, handoff, material=None, trigger="count", probe=None):
    previous = None if refs is None else {key: value for key, value in refs.items() if key != "answer"}
    origin = {"cycle": number, "root_slice_id": root_slice_id, "trigger": trigger, "previous": previous,
              "handoff": handoff, "material": material}
    if probe is not None:
        origin["probe"] = probe
    return origin


def _ref_of(path, data):
    return {"path": path, "sha256": hashlib.sha256(data).hexdigest(), "bytes": len(data)}


def prepare_cycle_inputs(data_dir: Path, task_id: str, cycle: int, root_slice_id: str,
                         source: dict | None = None, trigger: str = "count", provenance: dict | None = None,
                         probe: dict | None = None) -> dict:
    """Write handoff.md, review-source.md and the origin of cycle ``cycle`` (idempotent); return the origin.

    A counted cycle (2 or later) has no source. A continuous cycle (also the first) has the ``new_information``
    trigger and the stored source ref of its saved transition; ``provenance`` (kind, name, received_at) joins the
    material record. A cycle that a source probe started has ``probe`` {path, sha256} instead of a source.
    """
    mode = load_task(data_dir, task_id)["schedule"]["mode"]
    if mode == "count":
        if cycle < 2 or source is not None or trigger != "count":
            raise SubmissionError("Only a counted task has a cycle after the first.")
    elif mode != "continuous" or (source is None) == (probe is None) or trigger != "new_information":
        raise SubmissionError("A continuous cycle needs a review source or a probe and the new_information trigger.")
    if probe is not None and cycle < 2:
        raise SubmissionError("A source probe starts a cycle after the first.")
    directory = task_directory(data_dir, task_id)
    base = f"cycles/{cycle}/slices/{root_slice_id}"
    refs = text = handoff = material = changed = None
    if probe is not None:
        try:
            changed = read_probe(directory, probe)["changed"][:MAX_CHANGED]
        except ReviewError as exc:
            raise SubmissionError(str(exc), code=exc.code) from exc
    if cycle >= 2:
        refs = previous_refs(directory, cycle - 1)
        try:
            text = render_handoff(cycle=cycle - 1, report=refs["report"], decision_ref=refs["decision"],
                                  decision=refs["answer"], changed_urls=changed or ())
        except HandoffTooLarge as exc:
            raise SubmissionError(str(exc), code="handoff_too_large") from exc
        handoff = _ref_of(f"{base}/handoff.md", text.encode("utf-8"))
    material_text = None
    if source is not None:
        try:
            data = read_stored(directory, source)
        except ReviewError as exc:
            raise SubmissionError(str(exc), code=exc.code) from exc
        material_text = data.decode("utf-8")
        material = {**_ref_of(f"{base}/review-source.md", data), **(provenance or {})}
    origin = _origin(refs, root_slice_id, cycle, handoff, material, trigger, probe)
    open_cycle_state(directory, cycle)
    with lock_tree(directory, cycle):
        workspace = InitialSubmission(directory, cycle=cycle)
        try:
            for name, body in (("handoff.md", text), ("review-source.md", material_text)):
                if body is not None:
                    workspace.write_slice_file(root_slice_id, name, body, immutable=True)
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


def _read_ref(directory, ref, code):
    try:
        data = (directory / ref["path"]).read_bytes()
    except OSError as exc:
        raise SubmissionError(f"{ref['path']} is missing.", code=code) from exc
    if hashlib.sha256(data).hexdigest() != ref["sha256"] or len(data) != ref["bytes"]:
        raise SubmissionError(f"{ref['path']} changed.", code=code)


def verify_origin(directory: Path, origin: dict) -> None:
    """Recheck the previous cycle, the handoff and the review source against ``origin`` (before any Gleaner call)."""
    handoff = origin["handoff"]
    if origin["cycle"] >= 2:
        refs = previous_refs(directory, origin["cycle"] - 1)
        if _origin(refs, origin["root_slice_id"], origin["cycle"], handoff)["previous"] != origin["previous"]:
            raise SubmissionError("The previous cycle changed.", code=_INVALID)
        _read_ref(directory, handoff, _INVALID)
    probe = origin.get("probe")
    if probe is not None:
        try:
            read_probe(directory, probe)
        except ReviewError as exc:
            raise SubmissionError(str(exc), code="cycle_transition_conflict") from exc
    material = origin["material"]
    if material is not None:
        _read_ref(directory, material, "cycle_transition_conflict")
        try:
            read_stored(directory, {**material, "path": f"review/sources/{material['sha256']}.md"})
        except ReviewError as exc:
            raise SubmissionError(str(exc), code="cycle_transition_conflict") from exc
