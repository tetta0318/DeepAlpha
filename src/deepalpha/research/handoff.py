"""Render the deterministic handoff of a closed cycle for the next cycle's root.

Public: render_handoff, HandoffTooLarge, HANDOFF_LIMIT. Pure text; reads no files and imports nothing.
"""

HANDOFF_LIMIT = 64 * 1024
ANSWER_CHARS = 2000
NOTE_CHARS = 200
NOTES = 3


class HandoffTooLarge(ValueError):
    """The handoff would exceed 64 KiB."""


def _excerpt(text, limit, full_ref):
    if len(text) <= limit:
        return text
    return f"{text[:limit]}\n[省略: 全{len(text)}字のうち先頭{limit}字。完全版: {full_ref}]"


def render_handoff(*, cycle: int, report: dict, decision_ref: dict, decision: dict, changed_urls=()) -> str:
    """Return the UTF-8/LF handoff text: reference lines, answer, every open question, first notes.

    ``changed_urls`` (at most 20, from a source probe) adds the list of places to check first.
    """
    stopped = decision["action"] == "stop"
    body = decision["stop_reason"] if stopped else decision["answer"]
    questions = decision["open_questions"]
    evidence = decision["evidence"]
    lines = [
        "# 前周からの引継ぎ", "",
        f"前周: 第{cycle}周",
        f"報告: 区分 {report['kind']} / {report['path']} / sha256 {report['sha256']}",
        f"終端判断: {decision_ref['path']} / sha256 {decision_ref['sha256']}",
        f"根の title: {decision['title']}", "",
        f"## {'停止理由' if stopped else '回答'}", "",
        _excerpt(body, ANSWER_CHARS, decision_ref["path"]), "",
        f"## 未確認点（{len(questions)}件）", "",
        *(f"{i}. {q}" for i, q in enumerate(questions, 1)),
        *([] if questions else ["なし"]), "",
        f"## 根拠の先頭{min(NOTES, len(evidence))}件", "",
    ]
    for i, item in enumerate(evidence[:NOTES], 1):
        lines.append(f"{i}. {_excerpt(item['note'], NOTE_CHARS, decision_ref['path'])} ({item['source']})")
    if len(evidence) > NOTES:
        lines.append(f"[省略: 全{len(evidence)}件のうち{len(evidence) - NOTES}件。完全版: {decision_ref['path']}]")
    if changed_urls:
        lines.extend(["", f"## 取得元の点検で変化した URL（{len(changed_urls)}件、最初に確かめる候補）", ""])
        lines.extend(f"{i}. {url}" for i, url in enumerate(changed_urls, 1))
    text = "\n".join(lines) + "\n"
    if len(text.encode("utf-8")) > HANDOFF_LIMIT:
        raise HandoffTooLarge("The handoff exceeds 64 KiB.")
    return text
