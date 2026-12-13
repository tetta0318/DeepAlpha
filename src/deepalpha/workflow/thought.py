"""Validate and persist a completed thought slice under the submission lock."""

from uuid import uuid4

from ..failpoint import failpoint
from ..research import DecisionError, parse_decision, plan_next, render_decision_record
from ..workspace import InitialSubmission, InvalidTaskRecord


def _child_ids(saved_plan: dict) -> list[str]:
    children = saved_plan.get("children", [])
    if not isinstance(children, list) or not all(
        isinstance(child, dict) and "slice_id" in child for child in children
    ):
        raise InvalidTaskRecord("Invalid saved child slice IDs.")
    return [child["slice_id"] for child in children]


def collect_decision(
    workspace: InitialSubmission, spec: dict, mapping: dict, result: dict, collection: dict,
    catalog: dict | None = None,
) -> dict:
    slice_id = spec["slice_id"]
    artifact = collection["artifact"]
    previous = workspace.load_collection()
    committed = previous is not None and previous.get("status") in ("completed", "rejected")
    if committed and previous.get("artifact") != artifact:
        raise InvalidTaskRecord("Previously collected thought artifact has changed.")

    # The first decision or rejection also pins the artifact before the collection commits.
    for name in ("decision.json", "rejection.json"):
        if workspace.slice_file(slice_id, name).exists():
            if workspace.read_slice_file(slice_id, name).get("artifact") != artifact:
                raise InvalidTaskRecord("Previously collected thought artifact has changed.")

    try:
        decision = parse_decision(result["fields"]["decision_json"], spec, mapping, catalog=catalog)
    except DecisionError as exc:
        error = {"code": exc.code, "message": exc.message}
        if workspace.slice_file(slice_id, "decision.json").exists():
            raise InvalidTaskRecord("Thought decision differs from the accepted record.") from exc
        workspace.write_slice_file(slice_id, "rejection.json", {**error, "artifact": artifact}, immutable=True)
        failpoint("thought.rejection_saved")
        workspace.save_collection({**collection, "status": "rejected", "decision_error": error})
        failpoint("collect.committed")
        raise

    if workspace.slice_file(slice_id, "rejection.json").exists():
        raise InvalidTaskRecord("Thought decision differs from the rejected record.")
    next_path = workspace.slice_file(slice_id, "next.json")
    saved_plan = next_path.exists()
    if saved_plan:
        ids = _child_ids(workspace.read_slice_file(slice_id, "next.json"))
    elif committed:
        raise InvalidTaskRecord("Missing committed next.json.")
    else:
        ids = [str(uuid4()) for _ in decision.get("children", [])]
    plan = plan_next(spec, decision, artifact_sha256=artifact["sha256"], child_slice_ids=ids)
    decision_record = {
        "decision_version": spec["spec_version"], "task_id": spec["task_id"], "cycle": spec["cycle"],
        "slice_id": slice_id, "artifact": artifact, "decision": decision,
    }
    workspace.write_slice_file(slice_id, "decision.json", decision_record, immutable=True)
    # next.json precedes decision.md so child IDs are fixed before any record shows them.
    workspace.write_slice_file(slice_id, "next.json", plan, immutable=True)
    failpoint("thought.next_saved")
    workspace.write_slice_file(
        slice_id, "decision.md", render_decision_record(spec, decision, plan), immutable=True,
    )
    failpoint("thought.record_saved")
    directory = next_path.parent.relative_to(workspace.directory.resolve())
    collection.update(
        summary=result["fields"]["summary"],
        sources=[{"source": ref, "input": mapping[ref]} for ref in result["source_references"]],
        decision={
            "action": decision["action"], "title": decision["title"],
            "record": (directory / "decision.md").as_posix(), "next": (directory / "next.json").as_posix(),
            "children": [
                {key: child[key] for key in ("slice_id", "kind", "question")}
                for child in plan.get("children", [])
            ],
        },
    )
    workspace.save_collection(collection)
    failpoint("collect.committed")
    return collection
