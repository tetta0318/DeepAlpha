"""Run one single cycle from registration to a closed report with a bounded wait loop.
Public entry: run_cycle. Callers inject sleep; no lock is held while waiting.
"""

import math
import time
from pathlib import Path

from ..gleaner import SubmissionError, submission_target
from ..workspace import (
    InitialSubmission, InvalidTaskRecord, load_task, lock_initial_submission,
    lock_tree, task_directory,
)
from .advance import advance_tree, show_tree
from .cycle import cycle_phase
from .report import close_cycle
from .submit import submit_task


class RunError(ValueError):
    """The run cannot finish: the tree failed or stalled."""


def _saved_target(data_dir, task_id, config, project_id):
    """Check ownership and return the config and project to use, saved ones on resume."""
    with lock_initial_submission(data_dir, task_id) as workspace:
        saved = workspace.load()
        if saved is not None:
            if "single_cycle" not in workspace.cycle_state() or saved.get("kind") != "thought":
                raise InvalidTaskRecord("The registered root is not a single cycle root.")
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
    return nodes, list(state.get("applied_decisions", ())), slices


def _read(directory):
    with lock_tree(directory, 1):
        return InitialSubmission(directory).cycle_state()


def _closed(task_id, report, steps):
    return {"task_id": task_id, "status": "closed", "kind": report["kind"],
            "report": report["path"], "report_sha256": report["sha256"], "steps": steps}


def run_cycle(
    data_dir: Path, task_id: str, *, config: Path | None = None, project_id: str | None = None,
    command: str = "gleaner", max_steps: int = 120, poll_seconds: float = 5.0, sleep=time.sleep,
) -> dict:
    """Register, advance, wait and close a single cycle; return a closed or step_limit result."""
    if not isinstance(max_steps, int) or max_steps < 1:
        raise ValueError("The step limit must be a positive integer.")
    if not 0 < poll_seconds < math.inf:
        raise ValueError("The poll interval must be a positive finite number of seconds.")
    task = load_task(data_dir, task_id)
    directory = task_directory(data_dir, task_id)
    if task["schedule"]["mode"] != "once":
        raise SubmissionError("A single cycle requires a one-time task.")
    config, project_id, registered = _saved_target(data_dir, task_id, config, project_id)
    state = _read(directory) if registered else {"slices": []}
    if state.get("single_cycle", {}).get("status") == "closed":
        return _closed(task_id, close_cycle(data_dir, task_id), 0)
    if not registered:
        submit_task(data_dir, task_id, config=config, project_id=project_id, command=command,
                    kind="thought", purpose="single_cycle")
        state = _read(directory)
    if "tree" not in state:
        show_tree(data_dir, task_id)  # open the tree so its creation is not counted as progress
        state = _read(directory)

    before = _snapshot(state)
    for steps in range(1, max_steps + 1):
        advance_tree(data_dir, task_id, command=command)
        state = _read(directory)
        status = state["tree"]["status"]
        if status in ("answered", "stopped"):
            return _closed(task_id, close_cycle(data_dir, task_id), steps)
        if status in ("failed", "stalled"):
            raise RunError(f"The tree is {status}: {state['tree']['reason']}")
        after = _snapshot(state)
        if steps < max_steps and after == before:
            sleep(poll_seconds)
        before = after
    return {"task_id": task_id, "status": "step_limit", "phase": cycle_phase(state),
            "tree_status": status, "steps": max_steps}
