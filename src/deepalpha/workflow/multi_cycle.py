"""Run a counted or continuous task cycle by cycle: judge each outcome, reserve the next root and open the next cycle.

Public: run_counted, run_continuous (one closed cycle per call, then waiting_review). Verifies the saved config, catalog and reports before going on. Holds .ops.lock only around state changes (never while waiting); depends on run,
handoff and workspace.ops.
"""

import math
from pathlib import Path
import time
from uuid import uuid4

from ..failpoint import failpoint
from ..gleaner import SubmissionError, submission_target
from ..workspace import (
    InitialSubmission, is_stopped, load_ops, load_task, lock_ops, new_ops, refresh_context, save_ops, task_directory,
)
from .catalog import check_sources
from .events import sync_events
from .handoff import prepare_cycle_inputs
from .report import close_cycle
from .review import due_time, format_utc, open_review_cycle, periodic_review, review_hours, utc_now
from .run import RunError, run_cycle_at

MAX_COUNT = 3


def _state(directory, cycle):
    return InitialSubmission(directory, cycle=cycle).cycle_state()


def _open_next(data_dir, task_id, directory, ops, target):
    """Persist the transition, prepare the next cycle and replace ops once (idempotent on resume)."""
    last = ops["last_closed_cycle"]
    sha = _state(directory, last)["single_cycle"]["report"]["sha256"]
    transition = ops["transition"]
    if transition is None:
        ops["transition"] = transition = {
            "cycle": last + 1, "root_slice_id": str(uuid4()), "previous_report_sha256": sha,
            "source": None, "trigger": "count"}
        save_ops(directory, ops)
        failpoint("ops.transition_saved")
    elif transition["cycle"] != last + 1 or transition["previous_report_sha256"] != sha:
        raise SubmissionError("The saved transition differs from the closed cycle.", code="cycle_transition_conflict")
    prepare_cycle_inputs(data_dir, task_id, transition["cycle"], transition["root_slice_id"])
    failpoint("ops.cycle_prepared")
    ops.update(current_cycle=transition["cycle"], status="active", reason=None, transition=None, target=target)
    save_ops(directory, ops)
    failpoint("ops.cycle_opened")
    refresh_context(directory)
    return ops


def _refuse_stopped(directory):
    if is_stopped(directory):
        raise SubmissionError("The task is stopped.", code="task_stopped")


def _enter(data_dir, task_id, directory, target):
    with lock_ops(directory):
        _refuse_stopped(directory)
        ops = load_ops(directory)
        if ops is None:
            ops = new_ops()
            save_ops(directory, ops)
        if ops["status"] == "next_cycle":
            ops = _open_next(data_dir, task_id, directory, ops, target)
        return ops


def _settle(directory, number, hours=None):
    """Move the task state after cycle ``number`` closed, from the outcome saved with the closing.

    A continuous task (``hours``) also schedules its next review at the closing time plus ``hours``.
    """
    with lock_ops(directory):
        _refuse_stopped(directory)
        ops = load_ops(directory)
        if ops["last_closed_cycle"] is not None and ops["last_closed_cycle"] >= number:
            sync_events(directory, directory.name)
            return ops
        outcome = _state(directory, number)["outcome"]
        ops.update(status=outcome["task_status"], reason=outcome["reason"], last_closed_cycle=number)
        if hours is not None:
            ops["next_review_at"] = due_time(outcome["closed_at"], hours)
        save_ops(directory, ops)
        failpoint("ops.closed")
        refresh_context(directory)
        sync_events(directory, directory.name)
        return ops


def _fail(directory, exc):
    """Record the terminal failure of the tree; a stop that came first stays in force.

    The first failure of a cycle is pinned with its time in ``failed``; a later write never changes it.
    """
    with lock_ops(directory):
        _refuse_stopped(directory)
        ops = load_ops(directory)
        if (ops.get("failed") or {}).get("cycle") != ops["current_cycle"]:
            ops["failed"] = {"cycle": ops["current_cycle"], "reason": str(exc), "at": format_utc(utc_now())}
        ops.update(status="failed", reason=str(exc))
        save_ops(directory, ops)
    refresh_context(directory)
    sync_events(directory, directory.name)


def _target(directory, config, project_id):
    """Return the saved config and project of the first registration; a different given value conflicts."""
    saved = InitialSubmission(directory, cycle=1).load()
    if saved is None:
        return config, project_id, None
    if config is not None and str(submission_target(Path(config))[0]) != saved["gleaner_config"]:
        raise SubmissionError("The Gleaner config differs from the saved one.", code="submission_target_conflict")
    if project_id is not None and project_id != saved["submission"]["project_id"]:
        raise SubmissionError("The project differs from the saved one.", code="submission_target_conflict")
    project = saved["submission"]["project_id"]
    return Path(saved["gleaner_config"]), project, {key: saved[key] for key in (
        "gleaner_config", "gleaner_config_sha256", "source_root")} | {"project_id": project}


def _check_start(directory, target, catalog):
    """Refuse, before any write, a changed config file or a catalog that differs from the first cycle's."""
    if target is None:
        return
    _, digest, root = submission_target(Path(target["gleaner_config"]))
    if digest != target["gleaner_config_sha256"] or str(root) != target["source_root"]:
        raise SubmissionError("The Gleaner config changed since the first cycle.", code="submission_target_conflict")
    state = _state(directory, 1)
    if "single_cycle" in state:
        check_sources(InitialSubmission(directory, cycle=1), state, catalog)


def _report_fields(directory, number):
    outcome = _state(directory, number)["outcome"]
    return {"cycle": number, "reason": outcome["reason"], "report": outcome["report"]["path"],
            "report_sha256": outcome["report"]["sha256"], "kind": outcome["report"]["kind"]}


def run_counted(
    data_dir: Path, task_id: str, *, config: Path | None = None, project_id: str | None = None,
    command: str = "gleaner", max_steps: int = 120, poll_seconds: float = 5.0, sleep=time.sleep,
    catalog: bytes | None = None, fetcher=None, register: bool = True,
) -> dict:
    """Advance a counted task; one step budget covers every cycle of this call (``register=False``: a dispatch pass)."""
    if not isinstance(max_steps, int) or max_steps < 1:
        raise ValueError("The step limit must be a positive integer.")
    if not 0 < poll_seconds < math.inf:
        raise ValueError("The poll interval must be a positive finite number of seconds.")
    task = load_task(data_dir, task_id)
    schedule = task["schedule"]
    if schedule["mode"] != "count":
        raise SubmissionError("A counted run requires a counted task.")
    if schedule["max_cycles"] > MAX_COUNT:
        raise SubmissionError(f"A repeat count of {schedule['max_cycles']} is not supported.",
                              code="cycle_count_unsupported")
    directory = task_directory(data_dir, task_id)
    sync_events(directory, task_id)
    left, total = max_steps, 0
    while True:
        config_, project, target = _target(directory, config, project_id)
        if (load_ops(directory) or {}).get("status") != "closed":
            _check_start(directory, target, catalog)
        ops = _enter(data_dir, task_id, directory, target)
        number = ops["current_cycle"]
        if ops["status"] == "closed":
            close_cycle(data_dir, task_id, number)  # verifies the published report and its records
            return {"task_id": task_id, "status": "closed", "steps": total, **_report_fields(directory, number)}
        root = task_id if number == 1 else _state(directory, number)["origin"]["root_slice_id"]
        shared = catalog if catalog is not None or number == 1 else InitialSubmission(directory, cycle=number).read_catalog()
        try:
            result = run_cycle_at(data_dir, task_id, number, root, config=config_, project_id=project, command=command,
                                  max_steps=left, poll_seconds=poll_seconds, sleep=sleep, catalog=shared, fetcher=fetcher,
                                  register=register)
        except RunError as exc:
            _fail(directory, exc)
            raise
        total += result["steps"]
        left -= result["steps"]
        if result["status"] != "closed":
            return {**result, "cycle": number, "reason": None, "steps": total}
        ops = _settle(directory, number)
        done = ops["status"] == "closed"
        if done or left <= 0:
            return {"task_id": task_id, "status": "closed" if done else "step_limit", "steps": total,
                    **_report_fields(directory, number)}


def _waiting(data_dir, task_id, directory, ops, clock):
    """Report a waiting task again: the published report is verified, nothing is read or started."""
    number = ops["last_closed_cycle"]
    close_cycle(data_dir, task_id, number, clock)
    return {"task_id": task_id, "status": "waiting_review", "steps": 0, **_report_fields(directory, number),
            "reason": ops["reason"], "next_review_at": ops["next_review_at"]}


def _begin(data_dir, task_id, directory, target, catalog, clock):
    """Open the cycle that starts now (a pending source, a probe, or the first cycle) and return ops."""
    _check_start(directory, target, catalog)
    opened = open_review_cycle(data_dir, task_id, target=target, clock=clock)
    with lock_ops(directory):
        _refuse_stopped(directory)
        ops = opened or load_ops(directory)
        if opened is None:
            if ops is not None and ops["status"] not in ("ready", "active", "failed"):
                raise SubmissionError("The saved transition differs from the closed cycle.", code="cycle_transition_conflict")
            ops = ops or new_ops()
            ops.update(status="active" if ops["status"] == "ready" else ops["status"], target=target)
            save_ops(directory, ops)
        return ops


def run_continuous(
    data_dir: Path, task_id: str, *, config: Path | None = None, project_id: str | None = None,
    command: str = "gleaner", max_steps: int = 120, poll_seconds: float = 5.0, sleep=time.sleep,
    catalog: bytes | None = None, fetcher=None, clock=utc_now, register: bool = True,
) -> dict:
    """Advance a continuous task by at most one cycle; a waiting task starts with the review judgment."""
    if not isinstance(max_steps, int) or max_steps < 1:
        raise ValueError("The step limit must be a positive integer.")
    if not 0 < poll_seconds < math.inf:
        raise ValueError("The poll interval must be a positive finite number of seconds.")
    task = load_task(data_dir, task_id)
    if task["schedule"]["mode"] != "continuous":
        raise SubmissionError("A continuous run requires a continuous task.")
    directory = task_directory(data_dir, task_id)
    sync_events(directory, task_id)
    config_, project, target = _target(directory, config, project_id)
    ops = load_ops(directory)
    status = (ops or {}).get("status")
    if status == "stopped":
        return {"task_id": task_id, "status": "stopped", "cycle": ops["current_cycle"], "reason": ops["reason"], "steps": 0}
    if status == "waiting_review" and ops["transition"] is None:
        verdict = periodic_review(data_dir, task_id, clock=clock, fetcher=fetcher)
        if verdict["result"] in ("not_due", "no_change", "probe_failed"):
            return _waiting(data_dir, task_id, directory, load_ops(directory), clock)
    if status in (None, "ready", "waiting_review"):
        ops = _begin(data_dir, task_id, directory, target, catalog, clock)
    else:
        _check_start(directory, target, catalog)
    number = ops["current_cycle"]
    state = _state(directory, number)
    root = task_id if number == 1 else state["origin"]["root_slice_id"]
    shared = catalog if catalog is not None or number == 1 else InitialSubmission(directory, cycle=number).read_catalog()
    try:
        result = run_cycle_at(data_dir, task_id, number, root, config=config_, project_id=project, command=command,
                              max_steps=max_steps, poll_seconds=poll_seconds, sleep=sleep, catalog=shared,
                              fetcher=fetcher, clock=clock, register=register)
    except RunError as exc:
        _fail(directory, exc)
        raise
    if result["status"] != "closed":
        return {**result, "cycle": number, "reason": None}
    ops = _settle(directory, number, review_hours(task))
    return {"task_id": task_id, "status": "waiting_review", "steps": result["steps"], **_report_fields(directory, number),
            "next_review_at": ops["next_review_at"]}
