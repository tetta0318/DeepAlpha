"""Reserve a single cycle and derive its phase, instructions and decision checks from records.
Progression, registration and report writing belong to callers.
"""

from ..gleaner import SubmissionError
from ..research import cycle_spec, parse_catalog, root_thought_spec
from ..workspace import InitialSubmission, save_state
from . import tree
from .catalog import check_sources, reserve_acquisition, spec_version
from .evidence import evidence_attachments
from .handoff import verify_origin


def reserve_purpose(workspace, task, saved, kind, purpose, catalog=None):
    """Check ownership and reserve a new cycle under the initial submission lock.

    ``catalog`` holds the --sources bytes: it starts a version 2 cycle, or must match one.
    """
    state = workspace.cycle_state()
    if purpose is None:
        if "single_cycle" in state:
            raise SubmissionError("Root is reserved for a single cycle.")
        return
    if purpose != "single_cycle" or kind != "thought":
        raise SubmissionError("A single cycle requires a thought root.")
    cycle = state.get("single_cycle")
    if cycle is None and catalog is None and workspace.read_catalog() is not None:
        raise SubmissionError("A saved source catalog requires the same --sources to continue.")
    if catalog is not None and cycle is None:
        parse_catalog(catalog)
    version2 = catalog is not None or (cycle or {}).get("version") == 2
    mode = task["schedule"]["mode"]
    if mode == "count":
        if not (0 if version2 else 1) <= len(task["attachments"]) <= 36:
            raise SubmissionError("A counted task requires " + ("0" if version2 else "1") + " to 36 attachments.",
                                  code="cycle_input_budget")
    elif mode != "once" or not (0 if version2 else 1) <= len(task["attachments"]) <= 38:
        raise SubmissionError("A single cycle requires a one-time task with 1 to 38 attachments"
                              + (" (0 to 38 with a source catalog)." if version2 else "."))
    if cycle is not None:
        check_sources(workspace, state, catalog)
        return
    if saved is not None or state["slices"] or "tree" in state:
        raise SubmissionError("The existing root belongs to another purpose.")
    if catalog is not None:
        reserve_acquisition(workspace, state, catalog)
        return
    state["single_cycle"] = {"version": 1, "status": "active", "preliminary_node_id": None, "report": None}
    save_state(workspace.directory, state)


def cycle_role(state, node):
    """Select the role of the current node and round, including retries."""
    if node["node_id"] == state["tree"]["root_node_id"]:
        return {1: "root_preliminary", 2: "root_planning"}.get(node["round"], "root_summary")
    if node["node_id"] == state["single_cycle"]["preliminary_node_id"]:
        return "preliminary_start" if node["round"] == 1 else "preliminary_resume"
    return "branch" if node["kind"] == "thought" else "research_leaf"


def cycle_phase(state):
    """Derive the current phase, including the reserved and terminal states."""
    if "tree" not in state:
        return "preliminary"
    root = state["nodes"][state["tree"]["root_node_id"]]
    if root["status"] in tree.TERMINAL:
        return "synthesis"
    preliminary = state["single_cycle"]["preliminary_node_id"]
    if preliminary is None or state["nodes"][preliminary]["status"] not in tree.TERMINAL:
        return "preliminary"
    if root["round"] == 1:
        return "planning"
    if root["status"] == "waiting_children":
        return "research"
    return "planning" if root["round"] == 2 else "synthesis"


def round_spec(base, role, task):
    multi = task.get("schedule", {}).get("mode") in ("count", "continuous")
    return cycle_spec(base, role=role, effort=task["effort"], output_format=task["format"], multi=multi)


def require_prepared(directory, task, cycle, root_slice_id):
    """Refuse, before any write, a cycle after the first that is not a prepared counted cycle with this root ID."""
    if task["schedule"]["mode"] != "count":
        raise SubmissionError("A cycle after the first requires a counted task.")
    try:
        origin = InitialSubmission(directory, cycle=cycle).cycle_state().get("origin")
    except (OSError, ValueError):
        origin = None
    if not origin or origin.get("root_slice_id") != root_slice_id:
        raise SubmissionError("The cycle has no saved transition for this root slice ID.", code="cycle_not_prepared")
    verify_origin(directory, origin)


def thought_root_spec(task, sid, state):
    """Reproduce the registered spec for both ordinary and reserved thought roots."""
    base = root_thought_spec(task_id=task["task_id"], slice_id=sid, question=task["request"],
                             attachments=task["attachments"], spec_version=spec_version(state), cycle=state["cycle"],
                             material=[{"path": o["handoff"]["path"], "label": "前周からの引継ぎ"}
                                       for o in [state.get("origin")] if o])
    return round_spec(base, "root_preliminary", task) if "single_cycle" in state else base


def evidence_reachable(directory, state, sources):
    """Return whether any source reaches original material (an attachment or an answered page) through records."""
    return any(evidence_attachments(directory, state, sources))


def _root_violation(directory, state, plan, root):
    """Return a stall reason for a purpose-specific violation before applying a plan."""
    if plan["slice_id"] != root["slice_id"]:
        return None
    if root["round"] == 1 and plan["action"] == "spawn":
        children = plan["children"]
        if len(children) != 1 or children[0]["inputs"] != root["inputs"]:
            return "cycle_phase_invalid"
    if plan["action"] == "answer":
        decision = InitialSubmission(directory, cycle=state["cycle"]).read_slice_file(plan["slice_id"], "decision.json")["decision"]
        if not evidence_reachable(directory, state, (e["source"] for e in decision["evidence"])):
            return "cycle_evidence_unreachable"
    return None


def apply_cycle_decision(directory, state, plan, record):
    """Apply a checked decision and bind the preliminary child in the same state change."""
    root = state["nodes"][state["tree"]["root_node_id"]]
    reason = _root_violation(directory, state, plan, root)
    updated = tree.apply_next(state, plan, record, stall_reason=reason)
    if (updated is not state and root["round"] == 1 and plan["slice_id"] == root["slice_id"]
            and plan["slice_id"] in updated["applied_decisions"]):
        updated["single_cycle"]["preliminary_node_id"] = plan["children"][0]["slice_id"]
    return updated
