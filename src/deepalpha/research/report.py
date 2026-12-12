"""Render the final Markdown report from resolved evidence, without file access."""

import posixpath
import re
from urllib.parse import quote


def _link(label, path):
    label = re.sub(r"([\\\[\]])", r"\\\1", " ".join(label.splitlines()))
    return f"[{label}]({quote(posixpath.relpath(path, 'cycles/1'))})"


def render_report(task, decision, evidence, decision_path):
    """Render LF-terminated text. Evidence rows contain note, links (label, path), and status."""
    answered = decision["action"] == "answer"
    scope = task["scope"] if task["scope"] is not None else "指定なし"
    lines = ["# 調査報告", "", task["request"].splitlines()[0][:120], "",
             "## 依頼条件", "", f"- エフォート: {task['effort']}", f"- 出力形式: {task['format']}",
             f"- 対象範囲: {scope}", f"- 区分: {'answered' if answered else 'limited'}", "",
             "## 回答", ""]
    lines.extend([decision["answer"]] if answered else ["判定不能", "", decision["stop_reason"]])
    lines.extend(["", "## 根拠", ""])
    for row in evidence:
        references = "、".join(_link(label, path) for label, path in row["links"])
        if not references:
            references = f"裏付けなし（{row['status']}）" if row["status"] else "裏付けなし"
        lines.append(f"- {row['note']} — {references}")
    if not evidence:
        lines.append("なし")
    lines.extend(["", "## 未確認点", ""])
    lines.extend([f"- {q}" for q in decision["open_questions"]] or ["なし"])
    lines.extend(["", "## 記録", "", "- " + _link(task["request"].splitlines()[0][:120], decision_path),
                  "- [tree.md](tree.md)", ""])
    return "\n".join(lines).replace("\r\n", "\n").replace("\r", "\n")
