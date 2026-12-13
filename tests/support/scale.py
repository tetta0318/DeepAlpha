"""Scripts and cases for scale checks: an exception hidden in 49 cases, and trees of depth d and width b."""

from pathlib import Path
import re

from . import Scenario

MARK = "例外:"
SENTENCE = "例外: 37番目の事例は夜間も開館する。"


def cases(exception_at=37, total=49):
    """Attachment text with one line per case; the line at ``exception_at`` is the exception."""
    return "".join(f"{SENTENCE}\n" if n == exception_at else f"事例{n}: 通常の開館。\n"
                   for n in range(1, total + 1))


def scale_case(root, text):
    """Create a task whose only attachment is ``text``."""
    case = Scenario(Path(root))
    case.source.write_text(text)
    case.task = case.cli("create", "夜間開館は？", "--attach", str(case.source)).stdout.strip()
    case.directory = case.root / "data/tasks" / case.task
    case.cycle = case.directory / "cycles/1"
    return case


def level(state, node):
    """Number of thoughts from the root down to ``node`` (the root is 1)."""
    count = 0
    while node["parent_node_id"] is not None:
        node, count = state["nodes"][node["parent_node_id"]], count + 1
    return count + 1


def _attachment(inputs):
    return next((i for i, (_, role, _) in enumerate(inputs) if role == "attachment"), None)


def _copied(inputs, roles):
    """Return (position, line) of the first exception line in the inputs of the given roles, or None."""
    for position, (_, role, text) in enumerate(inputs):
        if role in roles:
            for line in text.splitlines():
                if line.strip().startswith(MARK):
                    return position, line.strip()
    return None


def _batch(node, total, size=10):
    start = len(node["children"])
    return range(start, min(total, start + size))


def exception_script(case, total=49):
    """Root -> one branch -> ``total`` case leaves in rounds of 10. Only leaves read the attachment.

    Digests and the branch copy an exception line from their ``material`` or ``child_result``
    inputs, and the root from its ``child_result`` inputs; none of them reads the attachment.
    """
    def respond(state, node, material):
        inputs = case.inputs(node["slice_id"])
        root = node["node_id"] == state["tree"]["root_node_id"]
        attach = _attachment(inputs)
        if node["kind"] == "research":
            number = int(re.search(r"\d+", node["question"]).group())
            return None, (), inputs[attach][2].splitlines()[number - 1], None
        if "digest_of" in node:
            found = _copied(inputs, {"material"})
        elif root and node["round"] == 1:
            return "spawn", [("thought", "前調査", attach)], "", None
        elif root and node["round"] == 2:
            return "spawn", [("thought", "枝", attach)], "", None
        elif node["question"] == "枝" and len(node["children"]) < total:
            batch = [("research", f"事例{n + 1}?", attach) for n in _batch(node, total)]
            return "spawn", batch, "", None
        elif node["question"] == "前調査":
            return "answer", (), "", "前調査は済んだ。"
        else:
            found = _copied(inputs, {"child_result"})
        position, text = found or (-1, "例外はなかった。")
        return "answer", (), "", text, position
    return respond


def tree_script(case, depth, width):
    """A chain of ``depth`` thoughts (root included); the deepest spawns ``width`` leaves, 10 per round."""
    def respond(state, node, material):
        inputs = case.inputs(node["slice_id"])
        attach = _attachment(inputs)
        if node["kind"] == "research":
            return None, (), "調査した。", None
        if "digest_of" in node:
            return "answer", (), "", "まとめた。"
        if level(state, node) < depth:
            if node["round"] == 1:
                return "spawn", [("thought", f"層{level(state, node) + 1}?", attach)], "", None
        elif len(node["children"]) < width:
            return "spawn", [("research", f"葉{n}?", attach) for n in _batch(node, width)], "", None
        return "answer", (), "", "検討した。"
    return respond
