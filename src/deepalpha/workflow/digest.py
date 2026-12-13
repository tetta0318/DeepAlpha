"""Plan and add digest nodes that shrink a parent's resume inputs. Entries: FANIN, plan_digests,
add_digests. Pure functions; imports only tree and the standard library.
"""

from copy import deepcopy

from . import tree

FANIN = 10


def _plan(decision, stall=None, groups=()):
    return {"decision": decision, "stall": stall, "groups": list(groups)}


def _sizes(count):
    groups = -(-count // FANIN)
    base, extra = divmod(count, groups)
    return [base + 1] * extra + [base] * (groups - extra)


def plan_digests(state, node_id):
    """Decide wait, resume, stall or digest for a parent and, for digest, the groups to build."""
    nodes = state["nodes"]
    node = nodes[node_id]
    if node["status"] != "waiting_children" or not tree.executable(state, node_id):
        return _plan("wait")
    if any(nodes[d]["status"] != "answered" for d in node.get("digests", [])):
        return _plan("stall", "digest_failed")
    items = tree.resume_items(state, node_id)
    if 2 + len(node["inputs"]) + len(items) <= tree.INPUT_LIMIT:
        return _plan("resume")
    if tree.INPUT_LIMIT - 2 - len(node["inputs"]) < 1:
        return _plan("stall", "input_limit")
    levels = {i: tree.item_level(state, i) for i in items}
    lowest = min(levels.values())
    candidates = [i for i in items if levels[i] == lowest]
    if len(candidates) == 1:
        candidates = items
    level = max(levels[i] for i in candidates) + 1
    sizes = _sizes(len(candidates))
    groups, start = [], 0
    for index, size in enumerate(sizes, 1):
        groups.append({"level": level, "index": index, "count": len(sizes),
                       "members": candidates[start:start + size]})
        start += size
    return _plan("digest", groups=groups)


def add_digests(state, node_id, groups, ids, fields):
    """Return a copy of state with one digest node per group, appended to the parent's digests."""
    if not len(groups) == len(ids) == len(fields):
        raise ValueError("Groups, IDs and fields must have the same length.")
    state = deepcopy(state)
    nodes = state["nodes"]
    parent = nodes[node_id]
    for group, new_id, text in zip(groups, ids, fields):
        if new_id in nodes or tree.slice_id_used(state, new_id):
            raise ValueError("A digest node ID must be new.")
        inputs = [tree.slice_path(state, parent["slice_id"], "decision")]
        inputs.extend(nodes[m]["result_path"] for m in group["members"])
        node = tree.new_node(new_id, "thought", text["question"], inputs, text["completion"],
                             node_id, parent["slice_id"], parent["round"])
        node["digest_of"] = {"level": group["level"], "index": group["index"],
                             "count": group["count"], "members": list(group["members"])}
        nodes[new_id] = node
        parent.setdefault("digests", []).append(new_id)
    return state
