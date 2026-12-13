"""Run one single cycle from registration to a closed report with a bounded wait loop.
Public entry: run_cycle; internal: run_cycle_at (any cycle). Callers inject sleep (and optionally a Fetcher); no lock is held while waiting.
"""

import math
import time
from pathlib import Path

from ..gleaner import SubmissionError, submission_target
from ..workspace import (
    InitialSubmission, InvalidTaskRecord, load_task, lock_initial_submission,
    lock_tree, task_directory,
)
from .acquire import cycle_fetcher
from .advance import AdvanceError, advance_tree, show_tree
from .catalog import check_sources
from .cycle import cycle_phase, require_prepared
from .evidence import fetch_counts
from .report import close_cycle
from .submit import submit_task


class RunError(ValueError):
    """The run cannot finish: the tree failed or stalled."""


def _saved_target(data_dir, task_id, config, project_id, cycle=1):
    """Check ownership and return the config and project to use, saved ones on resume."""
    with lock_initial_submission(data_dir, task_id, cycle) as workspace:
        saved = workspace.load()
        if saved is not None:
            if "single_cycle" not in workspace.cycle_state() or saved.get("kind") != "thought":
                exc = InvalidTaskRecord("The registered root is not a single cycle root.")
                exc.code = "root_purpose_conflict"
                raise exc
            if config is not None and str(submission_target(Path(config))[0]) != saved["gleaner_config"]:
                raise SubmissionError("The Gleaner config differs from the saved one.")
            if project_id is not None and project_id != saved["submission"]["project_id"]:
                raise SubmissionError("The project differs from the saved one.")
            config = saved["gleaner_config"]
            project_id = saved["submission"]["project_id"]
            if saved.get("gleaner_task_id"):
                return Path(config), project_id, True
    if config is None or project_id is None:
        raise SubmissionError("A first run requires --gleaner-config and --project-id.")
    return Path(config), project_id, False


def _snapshot(state):
    nodes = {k: (n["status"], n["round"], n["attempt"], n["slice_id"])
             for k, n in state.get("nodes", {}).items()}
    slices = {s["slice_id"]: s.get("status") for s in state["slices"]}
    fetches = [(f["fetch_id"], f["status"]) for f in state.get("fetches", ())]
    return nodes, list(state.get("applied_decisions", ())), slices, fetches


def _read(directory, cycle=1):
    with lock_tree(directory, cycle):
        return InitialSubmission(directory, cycle=cycle).cycle_state()


def _slice_workspace(directory, root_id, sid, cycle=1):
    return InitialSubmission(directory, None if sid == root_id else sid, cycle)


_ATTENTION_CATEGORIES = ("unresolved_attempt", "paused", "stopped", "unverified_setup", "kickstart_exhausted")


def _waiting(directory, state):
    """List submitted slices with their saved collection diagnostics, in record order."""
    workspace = InitialSubmission(directory, cycle=state["cycle"])
    root_id = (workspace.load() or {}).get("slice_id")
    waiting = []
    for entry in state["slices"]:
        if entry.get("status") != "submitted":
            continue
        record = _slice_workspace(directory, root_id, entry["slice_id"], state["cycle"]).load_collection() or {}
        waiting.append({
            "slice_id": entry["slice_id"], "node_id": entry["node_id"], "kind": entry["kind"],
            **{key: record.get(key) for key in (
                "status", "gleaner_state", "checkpoint_revision", "reason", "block", "retry_at", "attempt")},
        })
    return waiting


def _attention(waiting, gleaner):
    """Operator-actionable items from the saved Gleaner scheduler record and waiting slices."""
    items = []
    if gleaner:
        for category in gleaner.get("categories") or ():
            if category in _ATTENTION_CATEGORIES:
                items.append({"category": category, "reasons": gleaner.get("reasons")})
        for attempt in gleaner.get("outstanding_settlement") or ():
            owner = next((w["slice_id"] for w in waiting
                          if (w["attempt"] or {}).get("attempt_id") == attempt.get("attempt_id")), None)
            items.append({"category": "unresolved_attempt", "attempt_id": attempt.get("attempt_id"),
                          "phase": attempt.get("phase"), "settlement_state": attempt.get("settlement_state"),
                          "recovery_reason": attempt.get("recovery_reason"), "slice_id": owner})
    for item in waiting:
        recovery = (item["attempt"] or {}).get("recovery_reason")
        if item["gleaner_state"] == "blocked" or recovery is not None:
            items.append({"category": "blocked_slice", "slice_id": item["slice_id"],
                          "gleaner_state": item["gleaner_state"], "reason": item["reason"],
                          "recovery_reason": recovery})
    return items


def _step_limit(directory, task_id, state, status, steps, errors):
    with lock_tree(directory, state["cycle"]):
        waiting = _waiting(directory, state)
        gleaner = InitialSubmission(directory, cycle=state["cycle"]).load_gleaner_status()
    return {"task_id": task_id, "status": "step_limit", "phase": cycle_phase(state),
            "tree_status": status, "steps": steps, "waiting": waiting, "gleaner": gleaner,
            "attention": _attention(waiting, gleaner), "errors": errors}


def _closed(task_id, report, steps, state):
    result = {"task_id": task_id, "status": "closed", "kind": report["kind"],
              "report": report["path"], "report_sha256": report["sha256"], "steps": steps}
    if state["single_cycle"]["version"] == 2:
        result["retrieved"], result["unobtainable"] = fetch_counts(state)
    return result


def run_cycle(
    data_dir: Path, task_id: str, *, config: Path | None = None, project_id: str | None = None,
    command: str = "gleaner", max_steps: int = 120, poll_seconds: float = 5.0, sleep=time.sleep,
    catalog: bytes | None = None, fetcher=None, register: bool = True,
) -> dict:
    """Register, advance, wait and close a single cycle; return a closed or step_limit result.

    ``register=False`` is one dispatch pass: it prepares and advances but enqueues nothing ("prepared" when the root
    waits for its registration).
    """
    return _run(data_dir, task_id, 1, None, config=config, project_id=project_id, command=command,
                max_steps=max_steps, poll_seconds=poll_seconds, sleep=sleep, catalog=catalog, fetcher=fetcher,
                register=register)


def run_cycle_at(
    data_dir: Path, task_id: str, cycle: int, root_slice_id: str, *, config: Path | None = None,
    project_id: str | None = None, command: str = "gleaner", max_steps: int = 120,
    poll_seconds: float = 5.0, sleep=time.sleep, catalog: bytes | None = None, fetcher=None, clock=None,
    register: bool = True,
) -> dict:
    """Internal entry: open cycle ``cycle`` with the caller's root UUID v4 (cycle 1: the task ID) and run it."""
    task = load_task(data_dir, task_id)
    if cycle > 1 or task["schedule"]["mode"] == "continuous":
        require_prepared(task_directory(data_dir, task_id), {**task, "task_id": task_id}, cycle, root_slice_id)
    return _run(data_dir, task_id, cycle, root_slice_id, config=config, project_id=project_id,
                command=command, max_steps=max_steps, poll_seconds=poll_seconds, sleep=sleep,
                catalog=catalog, fetcher=fetcher, counted=True, clock=clock, register=register)


def _run(data_dir, task_id, cycle, root_slice_id, *, config, project_id, command, max_steps, poll_seconds,
         sleep, catalog, fetcher, counted=False, clock=None, register=True):
    if not isinstance(max_steps, int) or max_steps < 1:
        raise ValueError("The step limit must be a positive integer.")
    if not 0 < poll_seconds < math.inf:
        raise ValueError("The poll interval must be a positive finite number of seconds.")
    task = load_task(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    if cycle == 1 and task["schedule"]["mode"] != "once" and not (counted and task["schedule"]["mode"] in ("count", "continuous")):
        raise SubmissionError("A single cycle requires a one-time task.")
    config, project_id, registered = _saved_target(data_dir, task_id, config, project_id, cycle)
    state = _read(directory, cycle) if registered else {"slices": []}
    if registered:
        check_sources(InitialSubmission(directory, cycle=cycle), state, catalog)  # before any registration or call
    if state.get("single_cycle", {}).get("status") == "closed":
        return _closed(task_id, close_cycle(data_dir, task_id, cycle, clock), 0, state)
    if not registered:
        submit_task(data_dir, task_id, config=config, project_id=project_id, command=command,
                    kind="thought", purpose="single_cycle", catalog=catalog,
                    cycle=cycle, root_slice_id=root_slice_id, register=register)
        if not register:
            return {"task_id": task_id, "status": "prepared", "steps": 0}
        state = _read(directory, cycle)
    if "tree" not in state:
        show_tree(data_dir, task_id, cycle)  # open the tree so its creation is not counted as progress
        state = _read(directory, cycle)

    fetcher = fetcher or cycle_fetcher(directory, state)  # one Fetcher for every step
    before = _snapshot(state)
    errors = []
    for steps in range(1, max_steps + 1):
        try:
            advance_tree(data_dir, task_id, command=command, fetcher=fetcher, cycle=cycle, register=register)
            errors = []
        except AdvanceError as exc:
            if not exc.transient:
                raise
            errors = exc.errors
        state = _read(directory, cycle)
        status = state["tree"]["status"]
        if status in ("answered", "stopped"):
            return _closed(task_id, close_cycle(data_dir, task_id, cycle, clock), steps, state)
        if status in ("failed", "stalled"):
            raise RunError(f"The tree is {status}: {state['tree']['reason']}")
        after = _snapshot(state)
        if steps < max_steps and after == before:
            sleep(poll_seconds)
        before = after
    return _step_limit(directory, task_id, state, status, max_steps, errors)
