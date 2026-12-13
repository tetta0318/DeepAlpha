"""Render the conclusion change between two closed cycles as Markdown, without file access.

Entry: render_changes. Compares only the conclusion, the report class and the open questions; evidence and
slice IDs are listed as references and never count as a change. Deterministic: same input, same bytes.
"""

from difflib import SequenceMatcher
import posixpath
import re
from urllib.parse import quote

_SENTENCE_END = re.compile(r"(?<=[。！？!?])|(?<=\.)(?=\s)")


def _lines(text):
    """LF line endings and no trailing blanks per line; the lines keep their order."""
    return [line.rstrip() for line in str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")]


def _conclusion(decision):
    return decision["answer"] if decision["action"] == "answer" else decision["stop_reason"]


def _kind(decision):
    return "answered" if decision["action"] == "answer" else "limited"


def _sentences(questions):
    """Normalized sentences of all open questions, first occurrence only, in the original order."""
    found = []
    for question in questions:
        for line in _lines(question):
            for part in _SENTENCE_END.split(line):
                part = part.strip()
                if part and part not in found:
                    found.append(part)
    return found


def _shown(line):
    return line if line else "（空行）"


def _diff_lines(old, new):
    rows = []
    for tag, a0, a1, b0, b1 in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if tag == "equal":
            continue
        rows.extend(f"- 旧: {_shown(line)}" for line in old[a0:a1])
        rows.extend(f"- 新: {_shown(line)}" for line in new[b0:b1])
    return rows


def _link(label, path, cycle):
    label = re.sub(r"([\\\[\]])", r"\\\1", " ".join(str(label).split()))
    return f"[{label}]({quote(posixpath.relpath(path, f'cycles/{cycle}'))})"


def _group(title, items):
    return [f"### {title}", "", *([f"- {item}" for item in items] or ["なし"]), ""]


def render_changes(previous, current, material=None):
    """Render the LF-terminated changes.md of cycle ``current['cycle']`` against the cycle before it.

    ``previous`` and ``current`` hold cycle, slice_id, decision (the complete terminal decision),
    report {path, sha256} and decision_path (task-relative). ``material`` is None or {path, sha256, name}.
    """
    number = current["cycle"]
    old, new = previous["decision"], current["decision"]
    rows = _diff_lines(_lines(_conclusion(old)), _lines(_conclusion(new)))
    old_questions, new_questions = _sentences(old["open_questions"]), _sentences(new["open_questions"])
    resolved = [q for q in old_questions if q not in new_questions]
    added = [q for q in new_questions if q not in old_questions]
    remaining = [q for q in old_questions if q in new_questions]
    kinds = (_kind(old), _kind(new))
    unchanged = not rows and kinds[0] == kinds[1] and not resolved and not added
    lines = ["# 結論の変更報告", "", "## 比較した報告", ""]
    for label, side in (("前", previous), ("今", current)):
        link = _link(f"第{side['cycle']}周の報告", side["report"]["path"], number)
        lines.append(f"- {label}: {link}"
                     f" — SHA-256 {side['report']['sha256']}、区分 {_kind(side['decision'])}")
    lines.extend(["", "## 結論の変更", ""])
    lines.append(f"- 区分: {kinds[0]} → {kinds[1]}" if kinds[0] != kinds[1] else f"- 区分: {kinds[1]}（変更なし）")
    if unchanged:
        lines.append("- 結論・未確認点に変更なし")
    elif rows:
        lines.extend(rows)
    else:
        lines.append("- 結論の文面に変更なし")
    lines.extend(["", "## 解決した問い・残った問い", ""])
    lines.extend(_group("前だけ（解決した問い）", resolved))
    lines.extend(_group("前と今の両方（残った問い）", remaining))
    lines.extend(_group("今だけ（新たな問い）", added))
    lines.extend(["## 根拠", ""])
    for label, side in (("前", previous), ("今", current)):
        link = _link(f"第{side['cycle']}周 スライス {side['slice_id']}", side["decision_path"], number)
        lines.append(f"- {label}の終端判断: {link}")
    if material:
        lines.append(f"- 新資料: {_link(material.get('name') or material['path'], material['path'], number)}"
                     f" — SHA-256 {material['sha256']}")
    else:
        lines.append("- 新資料: なし")
    lines.append("")
    return "\n".join(lines)
