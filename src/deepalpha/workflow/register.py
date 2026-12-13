"""Register prepared slices of one cycle with Gleaner, one at a time, and tell what is prepared.

Public: AdvanceError, slice_error, register_prepared, next_prepared, find_slice. Callers hold the cycle lock;
every registration is preceded by a stop check. Depends on submit (the replayed payload) and workspace.
"""

from ..failpoint import failpoint
from ..gleaner import GleanerError
from ..workspace import InitialSubmission, is_stopped, mark_attempt, save_state
from . import tree
from .submit import register_submission


class AdvanceError(GleanerError):
    """One or more slices failed during an advance; the others were still processed.

    ``errors`` lists {stage, slice_id, code, transient, message} in collect, prepare,
    register order; ``transient`` is true only when every entry is transient.
    """

    def __init__(self, errors: list[dict]) -> None:
        message = "; ".join(f"{e['stage']} {e['slice_id']} {e['code']}: {e['message']}" for e in errors)
        super().__init__(message, code=errors[0]["code"], transient=all(e["transient"] for e in errors))
        self.errors = errors


def slice_error(stage: str, slice_id: str, exc: GleanerError) -> dict:
    return {"stage": stage, "slice_id": slice_id, "code": exc.code,
            "transient": exc.transient, "message": str(exc)}


def register_prepared(directory, state, command, *, key=None, limit=None):
    """Register prepared slices in state order, collecting per-slice failures.

    ``key`` restricts the call to the slice with that idempotency key and ``limit`` stops after that many successes.
    The stop record is checked right before each registration; a stop ends the loop without an error.
    """
    registered, errors = [], []
    for index in range(len(state["slices"])):
        entry = state["slices"][index]
        if entry["status"] != "prepared" or key not in (None, entry["idempotency_key"]):
            continue
        if limit is not None and len(registered) >= limit:
            break
        if is_stopped(directory):
            break
        sid = entry["slice_id"]
        workspace = InitialSubmission(directory, sid, state["cycle"])
        record = workspace.load()
        if "single_cycle" in state:
            mark_attempt(directory, state["cycle"], entry["idempotency_key"])
        try:
            external_id, _ = register_submission(record, command)
            failpoint("advance.enqueued")
        except GleanerError as exc:
            errors.append(slice_error("register", sid, exc))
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


def find_slice(directory, cycle, key=None):
    """Return {slice_id, key, gleaner_task_id, root} of the slice with ``key``, or of the first prepared one.

    The root is looked up in its own record; a prepared slice has no confirmed ID (None) in the state.
    """
    workspace = InitialSubmission(directory, cycle=cycle)
    root = workspace.load()
    if root is None:
        return None
    if key in (None, root["idempotency_key"]) and (key is not None or not root.get("gleaner_task_id")):
        return {"slice_id": root["slice_id"], "key": root["idempotency_key"],
                "gleaner_task_id": root.get("gleaner_task_id"), "root": True}
    if not root.get("gleaner_task_id"):
        return None
    for entry in workspace.cycle_state().get("slices", ()):
        if (key is None and entry["status"] == "prepared") or (key is not None and entry.get("idempotency_key") == key):
            return {"slice_id": entry["slice_id"], "key": entry["idempotency_key"],
                    "gleaner_task_id": None if entry["status"] == "prepared" else entry.get("gleaner_task_id"),
                    "root": False}
    return None


def next_prepared(directory, cycle):
    """Return the first slice waiting for registration (the root first), or None."""
    found = find_slice(directory, cycle)
    return found if found is not None and found["gleaner_task_id"] is None else None
