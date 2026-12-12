"""Advance a question tree one locked step, or rebuild its index from durable records."""

from pathlib import Path
from uuid import uuid4

from ..gleaner import GleanerError, submission_target
from ..research import DecisionError, child_spec, resume_spec
from ..workspace import (
    InitialSubmission, InvalidTaskRecord, load_state, load_task, lock_tree,
    regenerate_index, save_state, task_directory, write_result,
)
from . import tree
from .cycle import apply_cycle_decision, cycle_role, round_spec, thought_root_spec
from .collect import collect_slice
from .submit import prepare_submission, register_submission


def _open_tree(directory, task):
    workspace = InitialSubmission(directory)
    root = workspace.load()
    if not root or root.get("kind") != "thought" or not root.get("gleaner_task_id"):
        raise InvalidTaskRecord("Register the root with submit --kind thought first.")
    cycle = workspace.cycle_state()
    if "tree" in cycle:
        return root, load_state(directory, 1)

    sid = root["slice_id"]
    spec = thought_root_spec(task, sid, cycle)
    if workspace.read_slice_file(sid, "spec.json") != spec:
        raise InvalidTaskRecord("Saved root spec differs from the task.")
    state = tree.new_tree(spec, cycle)
    entry = next(s for s in state["slices"] if s["slice_id"] == sid)
    if "source_bytes" not in root:
        # Verify and upgrade sources of a registered 3A root before using its metrics.
        target = _target(root)
        record, metrics = prepare_submission(workspace, task, spec, target, root["submission"]["project_id"])
        if record["source_sha256"] != root["source_sha256"] or record["submission"] != root["submission"]:
            raise InvalidTaskRecord("Saved root submission differs from its inputs.")
        root.update(input_bytes=record["input_bytes"], source_bytes=record["source_bytes"])
        workspace.save(root, metrics)
    paths = root["submission"]["payload"]["sources"]
    digests = {i["path"]: root["source_sha256"][path] for i, path in zip(spec["inputs"], paths, strict=True)}
    entry.update(gleaner_task_id=root["gleaner_task_id"], idempotency_key=root["idempotency_key"],
                 input_sha256=tree.input_sha256(spec["inputs"], digests), input_bytes=root["input_bytes"])
    save_state(directory, state)
    return root, state


def _target(root):
    path, digest, sources = submission_target(Path(root["gleaner_config"]))
    target = {"gleaner_config": str(path), "gleaner_config_sha256": digest, "source_root": str(sources)}
    if any(root[key] != value for key, value in target.items()):
        raise InvalidTaskRecord("Gleaner submission target has changed.")
    return target


def _workspace(directory, root, sid):
    return InitialSubmission(directory, None if sid == root["slice_id"] else sid)


def _collect(directory, task, root, state, command):
    collections = {}
    errors = []
    for entry in state["slices"]:
        if entry["status"] != "submitted":
            continue
        sid = entry["slice_id"]
        workspace = _workspace(directory, root, sid)
        record = workspace.load_collection()
        if not record or record["status"] not in ("completed", "failed", "rejected"):
            try:
                collect_slice(workspace, task, command)
            except DecisionError:
                pass  # 3A has committed rejection.json and collection.json.
            except GleanerError as exc:
                errors.append(exc)
                continue
            record = workspace.load_collection()
        if (record["task_id"], record["cycle"], record["slice_id"], record["gleaner_task_id"]) != (
                task["task_id"], state["cycle"], sid, entry["gleaner_task_id"]):
            raise InvalidTaskRecord("Collection does not match the registered slice.")
        collections[sid] = record
    return collections, errors


def _take_results(directory, state, collections):
    for sid, record in collections.items():
        if record.get("kind") == "thought" and record["status"] == "completed":
            plan = InitialSubmission(directory).read_slice_file(sid, "next.json")
            if "single_cycle" in state:
                updated = apply_cycle_decision(directory, state, plan, record)
            else:
                updated = tree.apply_next(state, plan, record)
            if updated is state:
                raise InvalidTaskRecord("Accepted plan does not match its collection.")
            state = updated

    for record in collections.values():
        state = tree.collect_node(state, record)
    state = tree.abandon_blocked(state)
    for node in state["nodes"].values():
        if not node["result_path"] or node["result_sha256"]:
            continue
        sid = node["slice_id"]
        facts = {}
        if node["status"] in ("stopped", "answered"):
            if node["kind"] == "thought":
                decision = InitialSubmission(directory).read_slice_file(
                    sid, "decision.json")["decision"]
                facts = {**decision, "evidence": [e["source"] for e in decision["evidence"]]}
            else:
                record = collections[sid]
                facts = {"summary": record["summary"], "sources": [s["attachment"] for s in record["sources"]]}
        node["result_sha256"] = write_result(directory, node, facts)
    save_state(directory, state)
    return state


def _prepare(directory, task, root, state, node_id):
    node = state["nodes"][node_id]
    previous = next((s for s in state["slices"] if s["slice_id"] == node["slice_id"]), None)
    sid = str(uuid4()) if previous else node_id
    state = tree.prepare_slice(state, node_id, sid)
    node = state["nodes"][node_id]
    if node["status"] == "stalled":
        node["result_sha256"] = write_result(directory, node)
    else:
        entry = state["slices"][-1]
        workspace = InitialSubmission(directory, sid)
        source_id = None
        if node["attempt"] > 1:
            source_id = previous["slice_id"]
            spec = {**workspace.read_slice_file(source_id, "spec.json"), "slice_id": sid}
        elif node["round"] > 1:
            spec = resume_spec(node, entry["inputs"], task_id=task["task_id"], cycle=1, slice_id=sid)
        else:
            spec = child_spec(node, task_id=task["task_id"], cycle=1)
        if "single_cycle" in state and source_id is None:
            spec = round_spec(spec, cycle_role(state, node), task)
        record, metrics = prepare_submission(workspace, task, spec, _target(root),
                                             root["submission"]["project_id"], source_slice_id=source_id)
        if source_id and metrics["input_sha256"] != previous["input_sha256"]:
            raise InvalidTaskRecord("Retry inputs differ from the previous attempt.")
        workspace.write_slice_file(sid, "submission.json", record, immutable=True)
        entry.update(idempotency_key=record["idempotency_key"], gleaner_task_id=None, **metrics)
    save_state(directory, state)
    return state


def advance_tree(data_dir: Path, task_id: str, *, command: str = "gleaner") -> dict:
    """Collect, apply, prepare and register once under the cycle lock."""
    task = load_task(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    with lock_tree(directory, 1):
        root, state = _open_tree(directory, task)
        collections, errors = _collect(directory, task, root, state, command)
        state = _take_results(directory, state, collections)
        for node_id in state["nodes"]:
            if tree.executable(state, node_id):
                state = _prepare(directory, task, root, state, node_id)
        registered = []
        for index in range(len(state["slices"])):
            entry = state["slices"][index]
            if entry["status"] != "prepared":
                continue
            sid = entry["slice_id"]
            workspace = InitialSubmission(directory, sid)
            record = workspace.load()
            external_id, _ = register_submission(record, command)
            workspace.write_slice_file(sid, "submission.json", {**record, "gleaner_task_id": external_id},
                                       immutable=False)
            entry["gleaner_task_id"] = external_id
            state = tree.mark_submitted(state, sid)
            save_state(directory, state)
            registered.append(sid)
        regenerate_index(directory, state)
        if errors:
            raise errors[0]
        return {"status": state["tree"]["status"], "node_count": len(state["nodes"]),
                "registered_slices": registered}


def show_tree(data_dir: Path, task_id: str) -> dict:
    """Rebuild the current index without polling or registering work."""
    task = load_task(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    with lock_tree(directory, 1):
        _, state = _open_tree(directory, task)
        regenerate_index(directory, state)
        return {"status": state["tree"]["status"], "tree_path": str(directory / "cycles/1/tree.md")}
