"""Pure weighted choice of the next task by priority class (design 7C). No file access.

Public: RING, CLASSES, new_position, choose. Depends on nothing.
"""

RING = ("high", "normal", "high", "low", "high", "normal", "high")
CLASSES = ("high", "normal", "low")


def new_position() -> dict:
    """Return the position record of an allocator that has chosen nothing yet."""
    return {"position": 0, "last": {name: None for name in CLASSES}}


def choose(position: dict, candidates: list[tuple[str, str]]) -> tuple[str, dict] | None:
    """Return (task_id, next position record), or None when there is no candidate (position unchanged).

    The ring is scanned from the saved slot; slots of empty classes are skipped. Inside the class the
    smallest task ID after the class's previous choice wins, wrapping to the smallest.
    """
    groups: dict[str, list[str]] = {name: [] for name in CLASSES}
    for task_id, priority in candidates:
        if priority not in groups:
            raise ValueError(f"Unknown priority class: {priority!r}")
        groups[priority].append(task_id)
    if len({task_id for task_id, _ in candidates}) != len(candidates):
        raise ValueError("Duplicate candidate task ID.")
    start = position["position"]
    for offset in range(len(RING)):
        slot = (start + offset) % len(RING)
        members = sorted(groups[RING[slot]])
        if not members:
            continue
        previous = position["last"][RING[slot]]
        chosen = next((task_id for task_id in members if previous is None or task_id > previous), members[0])
        last = {**position["last"], RING[slot]: chosen}
        return chosen, {"position": (slot + 1) % len(RING), "last": last}
    return None
