"""Assemble the ordered inputs of a slice and hash them. Entries: slice_inputs, resume_items,
input_sha256, slice_path, fetch_path. Pure functions on state records; must not import tree or digest.
"""

from copy import deepcopy
import hashlib
import json


def slice_path(state, slice_id, name):
    """Return the task-relative path of a slice file such as brief, decision or result."""
    return f"cycles/{state['cycle']}/slices/{slice_id}/{name}.md"


def fetch_path(state, fetch_id, name):
    """Return the task-relative path of a fetch file such as result.md."""
    return f"cycles/{state['cycle']}/fetches/{fetch_id}/{name}"


def _input(path, role, label=None):
    return {"path": path, "role": role, "label": label or path.rsplit("/", 1)[-1]}


def _level(node):
    return node["digest_of"]["level"] if "digest_of" in node else 0


def _label(node):
    if "digest_of" in node:
        group = node["digest_of"]
        return f"中間まとめ（第{group['level']}段 {group['index']}/{group['count']}）"
    return "result.md"


def resume_items(state, node_id):
    """Return the top items of a parent: children replaced by their highest enclosing digest."""
    nodes = state["nodes"]
    parent = nodes[node_id]
    container = {m: d for d in parent.get("digests", []) for m in nodes[d]["digest_of"]["members"]}
    items = []
    for child in parent["children"]:
        while child in container:
            child = container[child]
        if child not in items:
            items.append(child)
    return items


def item_level(state, node_id):
    """Return the level of a top item: 0 for a child, the digest level otherwise."""
    return _level(state["nodes"][node_id])


def slice_inputs(state, node, slice_id, current):
    """Return the ordered inputs of the slice about to be prepared for a node."""
    if current and node["status"] == "pending":
        return deepcopy(current["inputs"])
    nodes = state["nodes"]
    inputs = []
    if node["kind"] == "thought":
        inputs.append(_input(slice_path(state, slice_id, "brief"), "brief", "目的・問いの資料"))
    if "digest_of" in node:
        parent = nodes[node["parent_node_id"]]
        inputs.append(_input(slice_path(state, parent["slice_id"], "decision"), "material", "親の判断記録"))
        inputs.extend(_input(nodes[m]["result_path"], "material", _label(nodes[m])) for m in node["digest_of"]["members"])
        return inputs
    inputs.extend(_input(p, "attachment" if p.startswith("attachments/") else "material")
                  for p in node["inputs"])
    if node["status"] == "waiting_children":
        inputs.append(_input(slice_path(state, node["slice_id"], "decision"), "material"))
        inputs.extend(_input(nodes[i]["result_path"], "child_result", _label(nodes[i]))
                      for i in resume_items(state, node["node_id"]))
    return inputs


def input_sha256(inputs, digests):
    """Hash the ordered path, role and file digest records as compact UTF-8 JSON."""
    records = [{"path": i["path"], "role": i["role"], "sha256": digests[i["path"]]} for i in inputs]
    data = json.dumps(records, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()
