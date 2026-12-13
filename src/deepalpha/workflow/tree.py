"""Pure transitions on JSON question-tree records, independent of storage and Gleaner.
Initialize a submitted root, apply collections and decisions, then prepare executable nodes.
"""

from copy import deepcopy
import json
import re
from uuid import UUID

from .inputs import input_sha256, item_level, resume_items, slice_inputs, slice_path


TERMINAL = {"answered", "stopped", "failed", "abandoned", "stalled"}
INPUT_LIMIT = 50
__all__ = ["INPUT_LIMIT", "TERMINAL", "abandon_blocked", "apply_next", "collect_node", "executable",
           "input_sha256", "item_level", "mark_submitted", "new_node", "new_tree", "prepare_slice",
           "resume_items", "slice_id_used", "slice_path", "stall"]


def new_node(slice_id, kind, question, inputs, completion, parent=None, parent_slice=None, round_=None):
    return {
        "node_id": slice_id, "kind": kind, "question": question, "inputs": list(inputs),
        "completion": list(completion), "parent_node_id": parent, "parent_slice_id": parent_slice,
        "parent_round": round_, "children": [], "depends_on": [], "status": "pending",
        "round": 1, "attempt": 1, "slice_id": slice_id, "result_path": None,
        "result_sha256": None, "reason": None,
    }


def new_tree(spec, cycle_state=None):
    """Initialize the registered thought root, retaining existing cycle and submission fields."""
    if spec["kind"] != "thought" or spec["parent_slice_id"] is not None:
        raise ValueError("A tree requires a submitted thought root.")
    state = deepcopy(cycle_state) if cycle_state is not None else {"cycle": spec["cycle"], "slices": []}
    if state["cycle"] != spec["cycle"] or "tree" in state:
        raise ValueError("Expected an uninitialized state for the root cycle.")
    root = spec["slice_id"]
    node = new_node(root, "thought", spec["question"], spec["child_inputs"], spec["completion"])
    node["status"] = "running"
    state.update(task_id=spec["task_id"], tree={"root_node_id": root, "status": "running", "reason": None},
                 nodes={root: node}, applied_decisions=[])
    entry = _slice(state, root)
    if entry is None:
        entry = {"slice_id": root}
        state["slices"].append(entry)
    entry.update(node_id=root, kind="thought", round=1, attempt=1, status="submitted",
                 inputs=deepcopy(spec["inputs"]))
    return state


def _slice(state, slice_id):
    return next((s for s in state["slices"] if s["slice_id"] == slice_id), None)


def slice_id_used(state, slice_id):
    """Return whether a slice ID is already taken by a node or a slice record."""
    return slice_id in state["nodes"] or _slice(state, slice_id) is not None


def _finish(state, node, status, reason=None):
    node.update(status=status, reason=reason, result_path=slice_path(state, node["slice_id"], "result"))
    if node["node_id"] == state["tree"]["root_node_id"]:
        state["tree"].update(status=status, reason=reason)


def executable(state, node_id):
    """Return whether all prerequisites to prepare a first, retry or resumed slice hold."""
    nodes = state["nodes"]
    node = nodes[node_id]
    if node["kind"] == "acquire":
        return False  # acquire nodes run in workflow/acquire.py, never as slices
    if node["status"] == "waiting_children":
        return all(nodes[c]["status"] in TERMINAL for c in [*node["children"], *node.get("digests", [])])
    if node["status"] != "pending":
        return False
    current = _slice(state, node["slice_id"])
    return (current is None or current["status"] in {"failed", "rejected"}) and all(
        nodes[d]["status"] == "answered" for d in node["depends_on"])


def _dependencies(state, parent, inputs):
    ancestors = set()
    ancestor = parent
    while ancestor:
        ancestors.add(ancestor["node_id"])
        ancestor = state["nodes"].get(ancestor["parent_node_id"])
    results = {n["result_path"]: n for n in state["nodes"].values() if n["result_path"]}
    dependencies = []
    for path in inputs:
        if re.fullmatch(r"cycles/[^/]+/(slices|fetches)/[^/]+/result\.md", path):
            target = results.get(path)
            if not target or target["status"] != "answered" or target["node_id"] in ancestors:
                return None
            dependencies.append(target["node_id"])
    return dependencies


def _signature(child):
    if child["kind"] == "acquire":
        return child["kind"], child["question"].strip(), json.dumps(child["request"], sort_keys=True, ensure_ascii=False)
    return child["kind"], child["question"].strip(), tuple(child["inputs"])


def _spawn(state, parent, plan):
    nodes = state["nodes"]
    additions = {}
    for child in plan["children"]:
        if child["parent_slice_id"] != plan["slice_id"]:
            return "tree_parent_not_thought"
        deps = _dependencies(state, parent, child["inputs"])
        if deps is None:
            return "tree_dependency_invalid"
        child_id = child["slice_id"]
        if child_id in nodes or child_id in additions or _slice(state, child_id):
            return "tree_slice_id_conflict"
        node = new_node(child_id, child["kind"], child["question"], child["inputs"],
                     [child["expected_output"], child["completion_criteria"]],
                     parent["node_id"], plan["slice_id"], parent["round"])
        node.update(depends_on=deps, expected_output=child["expected_output"],
                    completion_criteria=child["completion_criteria"])
        if child["kind"] == "acquire":
            node.update(slice_id=None, round=None, request=deepcopy(child["request"]), fetch_id=child_id)
        additions[child_id] = node
    answered = {_signature(nodes[c]) for c in parent["children"] if nodes[c]["status"] == "answered"}
    if parent["round"] > 1 and all(_signature(n) in answered for n in additions.values()):
        return "no_progress"
    nodes.update(additions)
    parent["children"].extend(additions)
    parent["status"] = "waiting_children"
    return None


def _current(state, collection):
    if collection["task_id"] != state["task_id"] or collection["cycle"] != state["cycle"]:
        return None
    entry = _slice(state, collection["slice_id"])
    if entry and entry.get("status") == "submitted":
        node = state["nodes"][entry["node_id"]]
        if node["slice_id"] == entry["slice_id"] and node["status"] == "running":
            return node
    return None


def apply_next(state, plan, collection, *, stall_reason=None):
    """Apply a 3A-validated plan only to its matching completed collection, once."""
    sid = plan["slice_id"]
    if sid in state["applied_decisions"] or collection["status"] != "completed":
        return state
    if (any(plan[k] != collection[k] for k in ("task_id", "cycle", "slice_id"))
            or plan["artifact_sha256"] != collection["artifact"]["sha256"]):
        return state
    current = _current(state, collection)
    if not current:
        return state
    if current["kind"] != "thought":
        return state
    state = deepcopy(state)
    node = state["nodes"][current["node_id"]]
    if stall_reason:
        reason = stall_reason
    elif plan["action"] == "spawn":
        reason = _spawn(state, node, plan)
    elif plan["answer_to"] != node["parent_slice_id"]:
        reason = "tree_answer_to_invalid"
    else:
        reason = None
        if plan["action"] == "answer":
            _finish(state, node, "answered")
        elif plan["action"] == "stop":
            _finish(state, node, "stopped", plan["stop_reason"])
        else:
            raise ValueError("Unknown next action.")
    _slice(state, sid)["status"] = "completed"
    if reason:
        _finish(state, node, "stalled", reason)
    else:
        state["applied_decisions"].append(sid)
    return state


def collect_node(state, collection):
    """Ingest a verified research completion or a terminal failure of the current attempt."""
    current = _current(state, collection)
    status = collection["status"]
    if not current or status not in {"completed", "failed", "rejected"}:
        return state
    if status == "completed" and current["kind"] != "research":
        return state
    state = deepcopy(state)
    node = state["nodes"][current["node_id"]]
    entry = _slice(state, node["slice_id"])
    entry["status"] = status
    if status == "completed":
        _finish(state, node, "answered")
    else:
        reason = {k: collection[k] for k in ("gleaner_state", "reason", "decision_error") if k in collection}
        entry["reason"] = {"status": status, **deepcopy(reason)}
        if reason.get("gleaner_state") == "cancelled" or node["attempt"] >= 2:
            _finish(state, node, "failed", entry["reason"])
        else:
            node.update(status="pending", reason=entry["reason"])
    return state


def abandon_blocked(state):
    """Propagate non-answer terminal dependencies to pending nodes, including their dependents."""
    state = deepcopy(state)
    nodes = state["nodes"]
    while True:
        changed = False
        for node in nodes.values():
            if node["status"] == "pending":
                for dep in node["depends_on"]:
                    if nodes[dep]["status"] in TERMINAL - {"answered"}:
                        _finish(state, node, "abandoned", {"depends_on": dep, "status": nodes[dep]["status"]})
                        changed = True
                        break
        if not changed:
            return state


def prepare_slice(state, node_id, slice_id):
    """Reserve an executable slice with caller-supplied ID, freezing its ordered inputs."""
    if not executable(state, node_id):
        return state
    node = state["nodes"][node_id]
    current = _slice(state, node["slice_id"])
    identifier = UUID(slice_id)
    if identifier.version != 4 or str(identifier) != slice_id:
        raise ValueError("A slice ID must be a canonical UUID v4.")
    if current is None:
        if slice_id != node_id:
            raise ValueError("A first slice must use the child ID from next.json.")
    elif slice_id in state["nodes"] or _slice(state, slice_id):
        raise ValueError("A retry or resumed round requires a fresh slice ID.")
    inputs = slice_inputs(state, node, slice_id, current)
    state = deepcopy(state)
    node = state["nodes"][node_id]
    if len(inputs) > INPUT_LIMIT:
        _finish(state, node, "stalled", "input_limit")
        return state
    if node["status"] == "waiting_children":
        node.update(round=node["round"] + 1, attempt=1)
    elif current:
        node["attempt"] += 1
    node.update(slice_id=slice_id, status="pending", reason=None)
    state["slices"].append({"slice_id": slice_id, "node_id": node_id, "kind": node["kind"],
                            "round": node["round"], "attempt": node["attempt"],
                            "status": "prepared", "inputs": inputs})
    return state


def mark_submitted(state, slice_id):
    """Mark a reserved slice as registered once its external submission is reconciled."""
    entry = _slice(state, slice_id)
    if not entry or entry["status"] != "prepared":
        return state
    state = deepcopy(state)
    _slice(state, slice_id)["status"] = "submitted"
    state["nodes"][entry["node_id"]]["status"] = "running"
    return state


def stall(state, node_id, reason):
    """Mark a node stalled with a reason and result path; the tree too when it is the root."""
    state = deepcopy(state)
    _finish(state, state["nodes"][node_id], "stalled", reason)
    return state
