"""Store the question-tree state and its derived Markdown files of one task directory.
Public entry points: lock_tree, load_state, save_state, write_result, regenerate_index.
Must not import research, workflow or cli; the state is a plain dict.
"""

from collections.abc import Iterator
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path, PurePosixPath
import re
from tempfile import NamedTemporaryFile

from .errors import check_cycle
from .ops import load_ops
from .report import ResultConflict, write_once

_KIND = {"research": "調査", "thought": "思考", "acquire": "取得"}
_SECTIONS = ("結論", "停止理由", "未確認点")


class InvalidTreeRecord(ValueError):
    """The stored tree state is malformed."""


@contextmanager
def lock_tree(directory: Path, cycle: int) -> Iterator[Path]:
    """Hold the per-cycle lock shared with the initial submission and yield the task directory."""
    cycle_dir = directory / "cycles" / str(check_cycle(cycle))
    cycle_dir.mkdir(parents=True, exist_ok=True)
    with (cycle_dir / ".submit.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield directory


def _replace_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            pending.write(data)
            pending.flush()
            os.fsync(pending.fileno())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def load_state(directory: Path, cycle: int) -> dict:
    """Read cycles/<n>/state.json and check the tree fields."""
    path = directory / "cycles" / str(cycle) / "state.json"
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise InvalidTreeRecord("Invalid cycle state.") from exc
    if (
        not isinstance(state, dict) or state.get("cycle") != cycle
        or not isinstance(state.get("slices"), list) or not isinstance(state.get("nodes"), dict)
        or not isinstance(state.get("tree"), dict) or not isinstance(state.get("applied_decisions"), list)
        or state["tree"].get("root_node_id") not in state["nodes"]
    ):
        raise InvalidTreeRecord("Invalid question-tree state.")
    return state


def save_state(directory: Path, state: dict) -> None:
    """Replace state.json in one atomic step; a failure leaves the previous state readable."""
    data = json.dumps(state, ensure_ascii=False) + "\n"
    _replace_bytes(directory / "cycles" / str(state["cycle"]) / "state.json", data.encode("utf-8"))


def _line(text: object) -> str:
    return " ".join(str(text).split())


def _bullets(items: object) -> list[str]:
    return [f"- {_line(item)}" for item in items or []] or ["- なし"]


def _reason(reason: object) -> tuple[str, str]:
    if isinstance(reason, dict):
        code = reason.get("reason") or reason.get("status") or "unknown"
        return str(code), json.dumps(reason, ensure_ascii=False, sort_keys=True, indent=2)
    return (str(reason), str(reason)) if reason else ("unknown", "なし")


def render_result(node: dict, facts: dict | None = None) -> str:
    """Render result.md of a terminal node from its record and the validated facts.

    facts: research answered {summary, sources}; thought answered {title, answer,
    open_questions, evidence}; stopped {title, open_questions, stop_reason}.
    """
    facts = facts or {}
    status, kind = node["status"], node["kind"]
    lines = [f"# 結果: {_line(node['question'])}", "",
             f"- ノード: {node['node_id']}", f"- 種類: {_KIND[kind]}", f"- 状態: {status}", "",
             "## 問い", "", node["question"], ""]
    if node.get("expected_output"):
        lines += ["## 期待する成果", "", node["expected_output"], ""]
    if status == "answered" and kind == "research":
        lines += ["## 要約", "", facts["summary"], "", "## 出典", *_bullets(facts.get("sources", []))]
    elif status == "answered":
        lines += ["## 判断", "", facts["title"], "", "## 結論", "", facts["answer"], "",
                  "## 未確認点", *_bullets(facts.get("open_questions", [])), "",
                  "## 根拠", *_bullets(facts.get("evidence", []))]
        if "digest_of" in node:
            lines += ["", "## まとめた結果", *_bullets([p for p in node["inputs"] if p.endswith("/result.md")])]
    elif status == "stopped":
        lines += ["## 判断", "", facts["title"], "", "## 停止理由", "",
                  facts.get("stop_reason", node["reason"]), "",
                  "## 未確認点", *_bullets(facts.get("open_questions", []))]
    else:
        code, detail = _reason(node["reason"])
        lines += ["## 理由コード", "", code, "", "## 最後に記録した理由", "", "```json", detail, "```", "",
                  "成果はありません。"]
    return "\n".join(lines) + "\n"


def write_result(directory: Path, node: dict, facts: dict | None = None) -> str:
    """Write result.md once at node['result_path']; return its SHA-256.

    An identical existing file is accepted; a different one raises ResultConflict.
    """
    # An acquire node's result is the text rendered by research; it is written as given.
    data = (facts if node["kind"] == "acquire" else render_result(node, facts)).encode("utf-8")
    path = directory / node["result_path"]
    return write_once(path, data)


def _link(start: str, target: str, label: str) -> str:
    relative = os.path.relpath(target, start or ".")
    return f"[{label}]({PurePosixPath(relative).as_posix()})"


def _section(directory: Path, path: str | None, names: tuple[str, ...]) -> list[str]:
    if not path:
        return []
    try:
        text = (directory / path).read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    found = []
    for name in names:
        match = re.search(rf"^## {name}\n\n?(.*?)(?=^## |\Z)", text, re.M | re.S)
        if match and match.group(1).strip():
            found += [f"## {name}", "", match.group(1).strip(), ""]
    return found


def _decision_title(directory: Path, slice_id: str, cycle: int) -> str | None:
    try:
        first = (directory / _slice_path(cycle, slice_id, "decision.md")).read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    return first.split("\n", 1)[0].removeprefix("# ").strip()


def _slice_path(cycle: int, slice_id: str, name: str) -> str:
    return f"cycles/{cycle}/slices/{slice_id}/{name}"


def _status(node: dict) -> str:
    return node["status"]


def _acquire(node: dict) -> tuple[str, str]:
    """Return the index label 取得：<問い>（<状態>） and the request note (URL or 検索「語」)."""
    request = node["request"]
    note = request["url"] if request["type"] == "page" else f"検索「{request['query']}」"
    return f"取得：{_line(node['question'])}（{node['status']}）", note


def _group(node):
    group = node["digest_of"]
    return f"第{group['level']}段 {group['index']}/{group['count']}"


def _summary(directory: Path, state: dict, node: dict) -> str:
    cycle, nodes = state["cycle"], state["nodes"]
    base = f"cycles/{cycle}/summaries"
    lines = [f"# まとめ: {_line(node['question'])}", "", f"- ノード: {node['node_id']}",
             f"- 状態: {_status(node)}", f"- 回: {node['round']}", "", "## 問い", "", node["question"], ""]
    if node.get("result_path"):
        lines += [_link(base, node["result_path"], "result.md"), ""]
    lines += _section(directory, node.get("result_path"), ("結論", "停止理由"))
    lines += ["## 判断記録"]
    decisions = [s for s in state["slices"] if s.get("node_id") == node["node_id"]
                 and s.get("status") == "completed" and s["slice_id"] in state["applied_decisions"]]
    lines += [f"- 回{s['round']}: " + _link(base, _slice_path(cycle, s["slice_id"], "decision.md"),
                                           _decision_title(directory, s["slice_id"], cycle) or "decision.md")
              for s in decisions] or ["- なし"]
    digest = "digest_of" in node
    lines += ["", "## まとめた結果" if digest else "## 直接の子"]
    children = node["digest_of"]["members"] if digest else node["children"]
    for child_id in children:
        child = nodes[child_id]
        shown = f"{_KIND[child['kind']]}: {_line(child['question'])} ({_status(child)})"
        note = ""
        if child["kind"] == "acquire":
            shown, note = _acquire(child)
            note = f" {note}"
        lines.append("- " + (_link(base, child["result_path"], shown) if child["result_path"] else shown) + note)
    if not children:
        lines.append("- なし")
    if not digest:
        lines += ["", "## 中間まとめ"]
        for digest_id in node.get("digests", []):
            item = nodes[digest_id]
            label = f"{_group(item)}（{len(item['digest_of']['members'])}件）"
            link = _link(base, item["result_path"], label) if item["result_path"] else label
            lines.append(f"- {link} [{item['status']}]")
        if not node.get("digests"):
            lines.append("- なし")
    lines += ["", "## 入力の大きさ"]
    for entry in state["slices"]:
        if entry.get("node_id") == node["node_id"]:
            size = f"{entry['input_bytes']} B" if entry.get("input_bytes") is not None else "不明"
            lines.append(f"- 回{entry['round']}・試行{entry.get('attempt', 1)}: "
                         f"{len(entry.get('inputs', []))}件、{size}（{entry['status']}）")
    lines += ["", "## 依存先"]
    lines += [f"- {_link(base, nodes[d]['result_path'], _line(nodes[d]['question']))}"
              if nodes[d]["result_path"] else f"- {_line(nodes[d]['question'])}" for d in node["depends_on"]]
    lines += ["- なし"] if not node["depends_on"] else []
    lines.append("")
    lines += _section(directory, node.get("result_path"), ("未確認点",))
    return "\n".join(lines).rstrip("\n") + "\n"


def _outline(state: dict, node_id: str, depth: int, lines: list[str]) -> None:
    node = state["nodes"][node_id]
    cycle = state["cycle"]
    base = f"cycles/{cycle}"
    target = (f"{base}/summaries/{node_id}.md" if node["kind"] == "thought" else node["result_path"])
    label = f"{_KIND[node['kind']]}: {_line(node['question'])}"
    if "digest_of" in node:
        label = f"中間まとめ（{_group(node)}、{len(node['digest_of']['members'])}件）"
    if node["kind"] == "acquire":
        label, note = _acquire(node)
        text = (_link(base, target, label) if target else label) + f" {note}"
        lines.append(f"{'  ' * depth}- {text}")
        return
    text = _link(base, target, label) if target else label
    depends = "、".join(_line(state["nodes"][d]["question"]) for d in node["depends_on"])
    lines.append(f"{'  ' * depth}- {text} [{_status(node)}]" + (f" 依存: {depends}" if depends else ""))
    for child in [*node["children"], *node.get("digests", [])]:
        _outline(state, child, depth + 1, lines)


def _ops_lines(directory: Path) -> list[str]:
    """The operating state of a managed task: cycle, status, waiting reason, latest report and changes."""
    ops = load_ops(directory)
    if ops is None:
        return []
    lines = [f"- 運用状態: 第{ops['current_cycle']}周 {ops['status']}"]
    if ops["reason"]:
        lines.append(f"- 待機理由: {_line(str(ops['reason']))}")
    last = ops["last_closed_cycle"]
    if last is not None:
        lines.append("- 最新の報告: " + _link("", f"cycles/{last}/report.md", "report.md"))
        if (directory / "cycles" / str(last) / "changes.md").is_file():
            lines.append("- 最新の差分: " + _link("", f"cycles/{last}/changes.md", "changes.md"))
    return lines


def refresh_context(directory: Path) -> None:
    """Rewrite context.md of a managed task from ops.json and the tree of its current cycle.

    A cycle that is opened but has no tree yet shows the last closed cycle's tree; nothing is written without ops.json.
    """
    ops = load_ops(directory)
    if ops is None:
        return
    for number in (ops["current_cycle"], ops["last_closed_cycle"]):
        try:
            state = load_state(directory, number)
        except (InvalidTreeRecord, OSError, TypeError):
            continue
        _replace_bytes(directory / "context.md", _context(directory, state).encode("utf-8"))
        return


def _context(directory: Path, state: dict) -> str:
    cycle, tree = state["cycle"], state["tree"]
    lines = ["# 現在の状況", "", f"- 木の状態: {tree['status']}"]
    if tree.get("reason"):
        lines.append(f"- 理由: {_reason(tree['reason'])[0]}")
    lines += _ops_lines(directory)
    cycle_record = state.get("single_cycle", {})
    if cycle_record.get("status") == "closed":
        lines.append("- 調査報告: " + _link("", cycle_record["report"]["path"], "report.md"))
    latest = state["applied_decisions"][-1] if state["applied_decisions"] else None
    if latest:
        title = _decision_title(directory, latest, cycle) or "decision.md"
        lines.append("- 最新の判断: " + _link("", _slice_path(cycle, latest, "decision.md"), title))
    lines += ["- 目次: " + _link("", f"cycles/{cycle}/tree.md", "tree.md"), "", "## 止まったノード"]
    problems = [n for n in state["nodes"].values() if n["status"] in {"stalled", "failed"}]
    lines += [f"- {n['status']}: " + _link("", n["result_path"], _line(n["question"]))
              if n["result_path"] else f"- {n['status']}: {_line(n['question'])}"
              for n in sorted(problems, key=lambda n: n["node_id"])] or ["- なし"]
    return "\n".join(lines) + "\n"


def regenerate_index(directory: Path, state: dict, *, update_context: bool = True) -> None:
    """Rebuild summaries/, tree.md and context.md from the state and immutable files.

    The same state and files give the same bytes. Callers run this after save_state
    and need not roll the state back when it fails. With update_context=False (a past cycle)
    the task-level context.md is left pointing at the cycle it already describes.
    """
    cycle = state["cycle"]
    base = directory / "cycles" / str(cycle)
    for node in state["nodes"].values():
        if node["kind"] == "thought":
            _replace_bytes(base / "summaries" / f"{node['node_id']}.md",
                           _summary(directory, state, node).encode("utf-8"))
    lines = ["# 問いの木", ""]
    _outline(state, state["tree"]["root_node_id"], 0, lines)
    _replace_bytes(base / "tree.md", ("\n".join(lines) + "\n").encode("utf-8"))
    if update_context:
        _replace_bytes(directory / "context.md", _context(directory, state).encode("utf-8"))
