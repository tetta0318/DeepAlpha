"""Run dispatch opportunities: one pass over every task, then at most one registration of one chosen task.

Public: dispatch. The pass prepares and collects but enqueues nothing; the reservation in dispatch.json is saved
before the registration and settled after the external ID is matched. Lock order: .dispatch.lock, .ops.lock,
cycle lock; no sleep anywhere. Depends on the run entries, register, allocation and workspace.
"""

from collections.abc import Callable
from pathlib import Path

from ..failpoint import failpoint
from ..gleaner import GleanerError, SubmissionError, submission_target
from ..workspace import (
    InitialSubmission, is_stopped, load_dispatch, load_ops, load_state, load_task, lock_dispatch, lock_ops,
    lock_tree, regenerate_index, release, reserve, settle, task_directory,
)
from .allocation import choose
from .events import sync_events
from .kinds import unsupported_reason
from .multi_cycle import run_continuous, run_counted
from .register import AdvanceError, find_slice, next_prepared, register_prepared
from .review import utc_now
from .run import RunError, run_cycle
from .submit import submit_task


def _entry(task_id, cycle, reason, message="", transient=False):
    return {"task_id": task_id, "cycle": cycle, "reason": reason, "message": message, "transient": transient}


def _mark(directory):
    """What a pass can change: the operating state and the first cycle record status."""
    ops = load_ops(directory)
    number = 1 if ops is None else ops["current_cycle"]
    single = InitialSubmission(directory, cycle=number).cycle_state().get("single_cycle", {})
    return (None if ops is None else (ops["status"], ops["current_cycle"], ops["last_closed_cycle"]),
            single.get("status"))


def _pass_one(data_dir, task_id, o) -> dict:
    """Pass over one task: {"excluded": reason} | {"error": entry} | {"progress", "candidate": (priority, cycle, key)|None}."""
    directory = task_directory(data_dir, task_id)
    task = load_task(data_dir, task_id)
    reason = unsupported_reason(directory, task)
    ops = load_ops(directory)
    if reason is not None:
        return {"excluded": reason}
    sync_events(directory, task_id)  # a crash between a record and its notification is repaired by the next pass
    if is_stopped(directory) or (ops or {}).get("status") == "stopped":
        return {"excluded": "stopped"}
    root = InitialSubmission(directory, cycle=1).load()
    number = 1 if ops is None else ops["current_cycle"]
    if root is not None and root["submission"]["project_id"] != o["project_id"]:
        return {"excluded": "other_project"}
    if root is not None and root["gleaner_config"] != str(o["target"]):
        return {"error": _entry(task_id, number, "submission_target_conflict", "The Gleaner config differs from the saved one.")}
    if (ops or {}).get("status") == "closed":
        return {"progress": False, "candidate": None}
    if (ops or {}).get("status") == "failed":
        return {"error": _entry(task_id, number, "task_failed", str(ops["reason"]))}
    started = root is not None or ops is not None
    catalog = None if started else o["catalog"]
    if not started and not task["attachments"] and catalog is None and not task["schedule"].get("watch_file"):
        return {"error": _entry(task_id, number, "source_material_required", "No attachment and no --sources.")}
    mode = task["schedule"]["mode"]
    run = {"count": run_counted, "continuous": run_continuous}.get(mode, run_cycle)
    before = _mark(directory)
    result = run(data_dir, task_id, config=o["config"], project_id=o["project_id"], command=o["command"], max_steps=1,
                 poll_seconds=1.0, sleep=lambda seconds: None, catalog=catalog, fetcher=o["fetcher"], register=False,
                 **({"clock": o["clock"]} if mode == "continuous" else {}))
    progress = _mark(directory) != before
    ops = load_ops(directory)
    number = 1 if ops is None else ops["current_cycle"]
    if result.get("errors"):
        first = result["errors"][0]
        return {"error": _entry(task_id, number, first["code"], first["message"], all(e["transient"] for e in result["errors"])),
                "progress": progress}
    if result["status"] not in ("prepared", "step_limit") or (ops or {}).get("status") in ("closed", "waiting_review"):
        return {"progress": progress, "candidate": None}
    found = next_prepared(directory, number)
    return {"progress": progress, "candidate": None if found is None else (task["priority"], number, found["key"])}


def _pass(data_dir, o, skip):
    """Return (candidates {task_id: (priority, cycle, key)}, errors, excluded, progress) of one pass."""
    candidates, errors, excluded, progress = {}, [], [], False
    for path in sorted((data_dir / "tasks").glob("*/task.json")):
        task_id = path.parent.name
        if task_id in skip:
            continue
        try:
            outcome = _pass_one(data_dir, task_id, o)
        except (OSError, ValueError, GleanerError) as exc:
            code = getattr(exc, "code", None) or ("tree_failed" if isinstance(exc, RunError) else "invalid_task_record")
            if code == "task_stopped":
                excluded.append({"task_id": task_id, "reason": "stopped"})
                continue
            errors.append(_entry(task_id, None, code, str(exc), bool(getattr(exc, "transient", False))))
            continue
        progress = progress or outcome.get("progress", False)
        if "excluded" in outcome:
            excluded.append({"task_id": task_id, "reason": outcome["excluded"]})
        if "error" in outcome:
            errors.append(outcome["error"])
        elif outcome.get("candidate"):
            candidates[task_id] = outcome["candidate"]
    return candidates, errors, excluded, progress


def _register_key(data_dir, task_id, directory, found, held, command):
    """Send the one frozen slice with the reserved key (replaying it is idempotent); return its external ID."""
    if found["root"]:
        saved = InitialSubmission(directory, cycle=held["cycle"]).load()
        reply = submit_task(data_dir, task_id, config=Path(saved["gleaner_config"]),
                            project_id=saved["submission"]["project_id"], command=command, kind="thought",
                            purpose="single_cycle", cycle=held["cycle"],
                            root_slice_id=None if held["cycle"] == 1 else found["slice_id"])
        return reply["gleaner_task_id"]
    with lock_tree(directory, held["cycle"]):
        state = load_state(directory, held["cycle"])
        state, registered, errors = register_prepared(directory, state, command, key=held["key"], limit=1)
        regenerate_index(directory, state)
        if errors:
            raise AdvanceError(errors)
        if not registered:
            raise SubmissionError("The task is stopped.", code="task_stopped")
        return next(e["gleaner_task_id"] for e in state["slices"] if e["slice_id"] == registered[0])


def _spend(data_dir, held, command) -> dict:
    """Register the reserved slice and settle; return an opportunity, or an error/excluded entry (reservation closed)."""
    task_id, cycle, key = held["task_id"], held["cycle"], held["key"]
    directory = task_directory(data_dir, task_id)
    try:
        with lock_ops(directory):
            if is_stopped(directory):
                release(data_dir)  # the old reservation is not sent
                return {"stopped": {"task_id": task_id, "reason": "stopped"}}
            found = find_slice(directory, cycle, key)
            if found is None:
                release(data_dir)
                return {"error": _entry(task_id, cycle, "reservation_unmatched", "The reserved key is not in the task.")}
            external = found["gleaner_task_id"]
            if external is None:
                external = _register_key(data_dir, task_id, directory, found, held, command)
    except SubmissionError as exc:
        if exc.code == "task_stopped":
            release(data_dir)
            return {"stopped": {"task_id": task_id, "reason": "stopped"}}
        settle(data_dir)  # the failed choice is passed over; the key waits in the task for its replay
        failpoint("dispatch.settled")
        return {"error": _entry(task_id, cycle, exc.code, str(exc), exc.transient)}
    except GleanerError as exc:
        settle(data_dir)
        failpoint("dispatch.settled")
        return {"error": _entry(task_id, cycle, exc.code, str(exc), exc.transient)}
    except (OSError, ValueError) as exc:  # a record damaged after the reservation must not block the other tasks
        settle(data_dir)
        failpoint("dispatch.settled")
        return {"error": _entry(task_id, cycle, "invalid_task_record", str(exc))}
    settle(data_dir)
    failpoint("dispatch.settled")
    return {"opportunity": {"task_id": task_id, "cycle": cycle, "key": key, "slice_id": found["slice_id"],
                            "gleaner_task_id": external}}


def _turn(data_dir, o, skip) -> dict:
    """One opportunity under .dispatch.lock: finish an old reservation, or pass, choose, reserve and register."""
    with lock_dispatch(data_dir):
        held = load_dispatch(data_dir)["reservation"]
        if held is not None:
            return {"progress": False, "errors": [], "excluded": [], **_spend(data_dir, held, o["command"])}
        candidates, errors, excluded, progress = _pass(data_dir, o, skip)
        picked = reserve(
            data_dir, lambda record: choose(
                {"position": record["position"], "last": record["last"]},
                [(task_id, value[0]) for task_id, value in candidates.items()]),
            lambda task_id: candidates[task_id][1:])
        if picked is None:
            return {"progress": progress, "errors": errors, "excluded": excluded, "idle": True}
        failpoint("dispatch.reserved")
        return {"progress": progress, "errors": errors, "excluded": excluded, **_spend(data_dir, picked, o["command"])}


def dispatch(
    data_dir: Path, *, config: Path, project_id: str, command: str = "gleaner", turns: int = 1,
    catalog: bytes | None = None, fetcher=None, clock: Callable = utc_now,
) -> dict:
    """Make up to ``turns`` successful registrations (one slice of one task each); return the summary.

    ``catalog`` (--sources) applies to tasks not yet started only. A failed choice does not count and its task is
    left out for the rest of the call. Result: status progress|idle, opportunities, errors, excluded.
    """
    if type(turns) is not int or turns < 1:
        raise ValueError("The number of turns must be a positive integer.")
    o = {"config": config, "target": submission_target(config)[0], "project_id": project_id, "command": command,
         "catalog": catalog, "fetcher": fetcher, "clock": clock}
    done, errors, excluded, skip, progress = [], [], [], set(), False
    while len(done) < turns:
        out = _turn(data_dir, o, skip)
        for item in out["errors"] + ([out["error"]] if "error" in out else []):
            errors.append(item)
            skip.add(item["task_id"])
        for item in out["excluded"] + ([out["stopped"]] if "stopped" in out else []):
            if item not in excluded:
                excluded.append(item)
            skip.add(item["task_id"])
        progress = progress or out["progress"]
        if "opportunity" in out:
            done.append(out["opportunity"])
        elif out.get("idle"):
            break
    return {"status": "progress" if done or progress else "idle", "opportunities": done,
            "errors": errors, "excluded": excluded}
