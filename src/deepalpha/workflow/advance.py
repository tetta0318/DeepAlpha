"""Advance a question tree one locked step, or rebuild its index from durable records."""

from pathlib import Path
from uuid import uuid4

from ..failpoint import failpoint
from ..gleaner import GleanerError, document_statuses, submission_target
from ..research import DecisionError, child_spec, digest_fields, digest_spec, resume_spec
from ..workspace import (
    InitialSubmission, InvalidTaskRecord, load_state, load_task, lock_tree,
    regenerate_index, save_state, task_directory, write_result,
)
from . import acquire, tree
from .digest import add_digests, plan_digests
from .catalog import load_catalog, spec_version
from .cycle import apply_cycle_decision, cycle_role, round_spec, thought_root_spec
from .collect import collect_slice
from .submit import prepare_submission, register_submission


_TERMINAL = ("completed", "failed", "rejected")


class AdvanceError(GleanerError):
    """One or more slices failed during an advance; the others were still processed.

    ``errors`` lists {stage, slice_id, code, transient, message} in collect, prepare,
    register order; ``transient`` is true only when every entry is transient.
    """

    def __init__(self, errors: list[dict]) -> None:
        message = "; ".join(f"{e['stage']} {e['slice_id']} {e['code']}: {e['message']}" for e in errors)
        super().__init__(message, code=errors[0]["code"], transient=all(e["transient"] for e in errors))
        self.errors = errors


def _error(stage: str, slice_id: str, exc: GleanerError) -> dict:
    return {"stage": stage, "slice_id": slice_id, "code": exc.code,
            "transient": exc.transient, "message": str(exc)}


def _open_tree(directory, task, number=1):
    workspace = InitialSubmission(directory, cycle=number)
    root = workspace.load()
    if not root or root.get("kind") != "thought" or not root.get("gleaner_task_id"):
        raise InvalidTaskRecord("Register the root with submit --kind thought first.")
    cycle = workspace.cycle_state()
    if "tree" in cycle:
        return root, load_state(directory, number)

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


def _workspace(directory, root, sid, cycle=1):
    return InitialSubmission(directory, None if sid == root["slice_id"] else sid, cycle)


def _batch_statuses(directory, root, pending, command, cycle=1):
    """Query Gleaner once for every slice that still needs it; keep the scheduler record."""
    ids = [entry["gleaner_task_id"] for entry in pending]
    try:
        answer = document_statuses(
            command, Path(root["gleaner_config"]), root["gleaner_config_sha256"],
            root["submission"]["project_id"], ids)
    except GleanerError as exc:
        return {task_id: exc for task_id in ids}
    InitialSubmission(directory, cycle=cycle).save_gleaner_status(answer["scheduler"])
    return answer["tasks"]


def _collect(directory, task, root, state, command):
    submitted = [e for e in state["slices"] if e["status"] == "submitted"]
    records = {e["slice_id"]: _workspace(directory, root, e["slice_id"], state["cycle"]).load_collection() for e in submitted}
    pending = [e for e in submitted
               if not records[e["slice_id"]] or records[e["slice_id"]]["status"] not in _TERMINAL]
    statuses = _batch_statuses(directory, root, pending, command, state["cycle"]) if pending else {}
    collections = {}
    errors = []
    for entry in submitted:
        sid = entry["slice_id"]
        workspace = _workspace(directory, root, sid, state["cycle"])
        record = records[sid]
        if entry in pending:
            try:
                collect_slice(workspace, task, command, status=statuses.get(entry["gleaner_task_id"]))
            except DecisionError:
                pass  # 3A has committed rejection.json and collection.json.
            except GleanerError as exc:
                errors.append(_error("collect", sid, exc))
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
            plan = InitialSubmission(directory, cycle=state["cycle"]).read_slice_file(sid, "next.json")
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
        if not node["result_path"] or node["result_sha256"] or node["kind"] == "acquire":
            continue
        sid = node["slice_id"]
        facts = {}
        if node["status"] in ("stopped", "answered"):
            if node["kind"] == "thought":
                decision = InitialSubmission(directory, cycle=state["cycle"]).read_slice_file(
                    sid, "decision.json")["decision"]
                facts = {**decision, "evidence": [e["source"] for e in decision["evidence"]]}
            else:
                record = collections[sid]
                facts = {"summary": record["summary"], "sources": [s["attachment"] for s in record["sources"]]}
        node["result_sha256"] = write_result(directory, node, facts)
        failpoint("advance.result_written")
    save_state(directory, state)
    failpoint("advance.ingested")
    return state


def _judge_parents(directory, state):
    resumable = set()
    for node_id in state["nodes"]:
        plan = plan_digests(state, node_id)
        decision = plan["decision"]
        if decision == "resume":
            resumable.add(node_id)
        elif decision == "stall":
            state = tree.stall(state, node_id, plan["stall"])
            node = state["nodes"][node_id]
            node["result_sha256"] = write_result(directory, node)
            failpoint("advance.result_written")
            save_state(directory, state)
        elif decision == "digest":
            groups = plan["groups"]
            question = state["nodes"][node_id]["question"]
            fields = [digest_fields(question, level=g["level"], index=g["index"],
                                    count=g["count"], size=len(g["members"]),
                                    spec_version=spec_version(state)) for g in groups]
            state = add_digests(state, node_id, groups, [str(uuid4()) for _ in groups], fields)
            save_state(directory, state)
            failpoint("advance.digests_planned")
    return state, resumable


def _prepare(directory, task, root, state, node_id, catalog=None):
    node = state["nodes"][node_id]
    previous = next((s for s in state["slices"] if s["slice_id"] == node["slice_id"]), None)
    sid = str(uuid4()) if previous else node_id
    state = tree.prepare_slice(state, node_id, sid)
    node = state["nodes"][node_id]
    if node["status"] == "stalled":
        node["result_sha256"] = write_result(directory, node)
        failpoint("advance.result_written")
    else:
        entry = state["slices"][-1]
        workspace = InitialSubmission(directory, sid, state["cycle"])
        source_id = None
        version = spec_version(state)
        if node["attempt"] > 1:
            source_id = previous["slice_id"]
            spec = {**workspace.read_slice_file(source_id, "spec.json"), "slice_id": sid}
        elif "digest_of" in node:
            spec = digest_spec(node, entry["inputs"], task_id=task["task_id"], cycle=state["cycle"], slice_id=sid,
                               spec_version=version)
        elif node["round"] > 1:
            spec = resume_spec(node, entry["inputs"], task_id=task["task_id"], cycle=state["cycle"], slice_id=sid,
                               spec_version=version)
        else:
            spec = child_spec(node, task_id=task["task_id"], cycle=state["cycle"], spec_version=version)
        if "single_cycle" in state and source_id is None and "digest_of" not in node:
            spec = round_spec(spec, cycle_role(state, node), task)
        record, metrics = prepare_submission(workspace, task, spec, _target(root),
                                             root["submission"]["project_id"], source_slice_id=source_id,
                                             catalog=catalog)
        if source_id and metrics["input_sha256"] != previous["input_sha256"]:
            raise InvalidTaskRecord("Retry inputs differ from the previous attempt.")
        workspace.write_slice_file(sid, "submission.json", record, immutable=True)
        failpoint("advance.files_prepared")
        entry.update(idempotency_key=record["idempotency_key"], gleaner_task_id=None, **metrics)
    save_state(directory, state)
    failpoint("advance.prepared")
    return state


def _register(directory, state, command):
    """Register every prepared slice, collecting per-slice failures."""
    registered, errors = [], []
    for index in range(len(state["slices"])):
        entry = state["slices"][index]
        if entry["status"] != "prepared":
            continue
        sid = entry["slice_id"]
        workspace = InitialSubmission(directory, sid, state["cycle"])
        record = workspace.load()
        try:
            external_id, _ = register_submission(record, command)
            failpoint("advance.enqueued")
        except GleanerError as exc:
            errors.append(_error("register", sid, exc))
            continue
        workspace.write_slice_file(sid, "submission.json", {**record, "gleaner_task_id": external_id},
                                   immutable=False)
        failpoint("advance.id_recorded")
        entry["gleaner_task_id"] = external_id
        state = tree.mark_submitted(state, sid)
        save_state(directory, state)
        failpoint("advance.submitted")
        registered.append(sid)
    return state, registered, errors


def advance_tree(data_dir: Path, task_id: str, *, command: str = "gleaner", fetcher=None, cycle: int = 1) -> dict:
    """Collect, apply, prepare and register once under the cycle lock.

    ``fetcher`` runs acquire nodes (at most four per call); by default the cycle's own Fetcher is built.
    Slice-level Gleaner failures do not stop the other slices; they are raised together
    as AdvanceError after the state and index are saved.
    """
    task = load_task(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    with lock_tree(directory, cycle):
        catalog = load_catalog(directory, InitialSubmission(directory, cycle=cycle).cycle_state())
        root, state = _open_tree(directory, task, cycle)
        collections, errors = _collect(directory, task, root, state, command)
        state = _take_results(directory, state, collections)
        state = acquire.settle(directory, state)  # results of acquire nodes finalized before a stop
        state, resumable = _judge_parents(directory, state)
        for node_id in state["nodes"]:
            if state["nodes"][node_id]["status"] == "waiting_children" and node_id not in resumable:
                continue
            if tree.executable(state, node_id):
                try:
                    state = _prepare(directory, task, root, state, node_id, catalog)
                except GleanerError as exc:
                    errors.append(_error("prepare", node_id, exc))
        state = acquire.step(directory, state, catalog, fetcher)
        state, registered, register_errors = _register(directory, state, command)
        errors.extend(register_errors)
        regenerate_index(directory, state)
        if errors:
            raise AdvanceError(errors)
        return {"status": state["tree"]["status"], "node_count": len(state["nodes"]),
                "registered_slices": registered}


def show_tree(data_dir: Path, task_id: str, cycle: int = 1, *, update_context: bool = True) -> dict:
    """Rebuild a cycle's index without polling or registering work.

    ``update_context=False`` keeps task-level context.md on the cycle it already describes.
    """
    task = load_task(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    with lock_tree(directory, cycle):
        load_catalog(directory, InitialSubmission(directory, cycle=cycle).cycle_state())
        _, state = _open_tree(directory, task, cycle)
        regenerate_index(directory, state, update_context=update_context)
        return {"status": state["tree"]["status"], "tree_path": str(directory / f"cycles/{cycle}/tree.md")}
