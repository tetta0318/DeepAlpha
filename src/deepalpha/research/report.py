"""Render the final Markdown report from resolved evidence, without file access.

Entries: render_report, page_label. Strings that came from the web (titles, final URLs) are flattened
to one line and escaped here, so that they cannot start a Markdown line, heading or link.
"""

import posixpath
import re
import unicodedata
from urllib.parse import quote


class _Escaped(str):
    """A link label that is already safe Markdown and must not be escaped again."""


def _flat(text):
    """One line without control, format or separator characters (no line break survives)."""
    text = " ".join(str(text).split())
    return "".join(c for c in text if unicodedata.category(c) not in ("Cc", "Cf", "Cs", "Co", "Cn"))


def _escape(text):
    """Flatten a web-controlled text and backslash-escape the characters with inline Markdown meaning."""
    return _Escaped(re.sub(r"([\\`*_{}\[\]<>()#+!|~&$])", r"\\\1", _flat(text)))


def _url(text):
    """A web-controlled URL for plain text: only URL characters stay, the rest is percent-encoded."""
    return quote(_flat(text), safe="/:?#&=%+,;@$~.-").replace("_", "%5F")


def _ident(text):
    """An identifier such as a source ID stays as it is when it has no characters with Markdown meaning."""
    return text if re.fullmatch(r"[A-Za-z0-9-]+", str(text)) else _escape(text)


def page_label(title, final_url):
    """The link text of a retrieved page: 取得「title」, or the final URL when there is no title."""
    return _Escaped(f"取得「{_escape(_flat(title or '') or final_url)}」")


def _link(label, path, cycle=1):
    if not isinstance(label, _Escaped):
        label = re.sub(r"([\\\[\]])", r"\\\1", " ".join(label.splitlines()))
    return f"[{label}]({quote(posixpath.relpath(path, f'cycles/{cycle}'))})"


_BASIS = {"fact": "事実", "inference": "推定"}


def _references(links, cycle=1):
    return "、".join(_link(label, path, cycle) for label, path in links)


def _claim_lines(claims, cycle=1):
    lines = []
    for claim in claims:
        text, links = _flat(claim["statement"]), claim["links"]
        if claim["basis"] == "fact":
            lines.append(f"- [事実] {text} — {_references(links, cycle)}" if links else f"- [事実・裏付けなし] {text}")
        else:
            lines.append(f"- [推定] {text}" + (f" — 手掛かり: {_references(links, cycle)}" if links else ""))
    return lines or ["なし"]


def _page_lines(pages, cycle=1):
    lines = []
    for number, page in enumerate(pages, 1):
        shown = _escape(_flat(page["title"] or "") or page["final_url"])
        kind = "検索結果（根拠に使わない）" if page["search"] else f"根拠に使用: {'はい' if page['used'] else 'いいえ'}"
        lines.append(
            f"{number}. {_link(shown, page['path'], cycle)} — {_url(page['final_url'])}、取得 {_flat(page['retrieved_at'])}、"
            f"HTTP {_flat(page['http_status'])}、本文 SHA-256 {_flat(page['text_sha256'])}、{kind}"
            + (f"、先の試行の失敗: {_flat(page['prior'])}" if page["prior"] else ""))
    return lines or ["なし"]


def _failed_lines(failed):
    lines = []
    for item in failed:
        target = _url(item["url"]) if item["url"] else f"検索「{_escape(item['query'])}」（{_ident(item['source'])}）"
        status = "なし" if item["http_status"] is None else _flat(item["http_status"])
        lines.append(f"- {target} — {item['description']}（{_flat(item['reason'])}、HTTP {status}、"
                     f"試行 {_flat(item['attempt'])}回）")
    return lines or ["なし"]


_ORIGINS = {"watch": "監視ファイル", "manual": "手動で渡された資料"}


def render_report(task, decision, evidence, decision_path, acquired=None, cycle=1, material=None):
    """Render LF-terminated text. Evidence rows contain note, links (label, path), and status.

    ``acquired`` is None for a version 1 cycle (the text is then the stage 4 report); for version 2 it holds
    catalog_sha256, started_at, claims (statement, basis, links), pages and failed rows.
    """
    answered = decision["action"] == "answer"
    scope = task["scope"] if task["scope"] is not None else "指定なし"
    lines = ["# 調査報告", "", task["request"].splitlines()[0][:120], "",
             "## 依頼条件", "", f"- エフォート: {task['effort']}", f"- 出力形式: {task['format']}",
             f"- 対象範囲: {scope}", f"- 区分: {'answered' if answered else 'limited'}"]
    if acquired:
        lines.append(f"- 資料の取得: 情報源一覧 {acquired['catalog_sha256']}、開始 {acquired['started_at']}")
    lines.extend(["", "## 回答", ""])
    lines.extend([decision["answer"]] if answered else ["判定不能", "", decision["stop_reason"]])
    if acquired:
        lines.extend(["", "## 主張と根拠", ""])
        lines.extend(_claim_lines(acquired["claims"], cycle) if answered else ["なし"])
    lines.extend(["", "## 根拠", ""])
    for row in evidence:
        references = _references(row["links"], cycle)
        if not references:
            references = f"裏付けなし（{row['status']}）" if row["status"] else "裏付けなし"
        lines.append(f"- {row['note']} — {references}")
    if not evidence:
        lines.append("なし")
    if acquired:
        lines.extend(["", "## 取得した資料", "", *_page_lines(acquired["pages"], cycle),
                      "", "## 取得できなかった資料", "", *_failed_lines(acquired["failed"])])
    lines.extend(["", "## 未確認点", ""])
    lines.extend([f"- {q}" for q in decision["open_questions"]] or ["なし"])
    if material:
        lines.extend(["", "## 今周の不変コピーと由来", "", "- 不変コピー: " + _link(material.get("name") or material["path"], material["path"], cycle)
                      + f" — SHA-256 {material['sha256']}",
                      f"- 由来: {_ORIGINS.get(material.get('kind'), '不明')}（元の名前 {_flat(material.get('name') or '不明')}）",
                      f"- 受領時刻: {material.get('received_at') or '不明'}"])
    lines.extend(["", "## 記録", "", "- " + _link(task["request"].splitlines()[0][:120], decision_path, cycle),
                  "- [tree.md](tree.md)", ""])
    return "\n".join(lines).replace("\r\n", "\n").replace("\r", "\n")
