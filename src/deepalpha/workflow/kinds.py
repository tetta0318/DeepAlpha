"""Tell which saved tasks the multi-task operations (dispatch, stop) manage.

Public: unsupported_reason. Reads the task and root records only; it never writes and invents no cycle.
"""

from ..workspace import InitialSubmission


def unsupported_reason(directory, task: dict) -> str | None:
    """Return a reason code for a task that is not a single-cycle based task, or None when it is managed.

    A 1A record has no first cycle (unsupported_task_format); a started general 2A/3B tree or research root
    must not gain a cycle purpose (root_purpose_conflict). A task without a root is managed.
    """
    if task.get("cycle") != 1:
        return "unsupported_task_format"
    workspace = InitialSubmission(directory, cycle=1)
    root = workspace.load()
    if root is None:
        return None
    if root.get("kind") != "thought" or "single_cycle" not in workspace.cycle_state():
        return "root_purpose_conflict"
    return None
