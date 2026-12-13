"""Check the report's byte contract across all effort and output settings."""

from itertools import product
import re
from unittest import TestCase

from deepalpha.research import page_label, render_report


class ReportTests(TestCase):
    def test_nine_report_shapes(self):
        formats = {"report": "要旨と根拠", "list": "- 対象と判断", "ranking": "比較軸と同順位"}
        for effort, fmt in product(("overview", "standard", "detailed"), formats):
            with self.subTest(effort=effort, fmt=fmt):
                request = "問" * 121 + "\n補足"
                task = dict(request=request, scope=None, effort=effort, format=fmt)
                answer = formats[fmt] + "\r\n次の行"
                decision = dict(action="answer", answer=answer, open_questions=["年度は？"])
                evidence = [dict(note="表を確認", status=None,
                                 links=[("a[b].md", "attachments/1/a[b].md")])]
                text = render_report(task, decision, evidence, "cycles/1/slices/root/decision.md")
                expected = (f"# 調査報告\n\n{'問' * 120}\n\n## 依頼条件\n\n- エフォート: {effort}\n"
                            f"- 出力形式: {fmt}\n- 対象範囲: 指定なし\n- 区分: answered\n\n"
                            f"## 回答\n\n{formats[fmt]}\n次の行\n\n## 根拠\n\n"
                            "- 表を確認 — [a\\[b\\].md](../../attachments/1/a%5Bb%5D.md)\n\n"
                            f"## 未確認点\n\n- 年度は？\n\n## 記録\n\n- [{'問' * 120}]"
                            "(slices/root/decision.md)\n- [tree.md](tree.md)\n")
                self.assertEqual(text.encode(), expected.encode())

    def test_empty_limited_report(self):
        text = render_report(dict(request="問い", scope="中央館", effort="standard", format="list"),
                             dict(action="stop", stop_reason="費用資料がない", open_questions=[]),
                             [], "cycles/1/slices/root/decision.md")
        for part in ("区分: limited", "対象範囲: 中央館", "判定不能\n\n費用資料がない",
                     "## 根拠\n\nなし", "## 未確認点\n\nなし"):
            self.assertIn(part, text)


def acquired(**page):
    row = dict(title="人口表", final_url="https://stats.example.go.jp/table", retrieved_at="2026-01-01T00:00:00Z",
               http_status=200, text_sha256="a" * 64, path="cycles/1/fetches/f1/result.md", search=False,
               used=True, prior="")
    row.update(page)
    return dict(catalog_sha256="b" * 64, started_at="2026-01-01T00:00:00Z",
                claims=[dict(statement="人口は100人", basis="fact", links=[(page_label("人口表", row["final_url"]), row["path"])]),
                        dict(statement="根拠なし", basis="fact", links=[]),
                        dict(statement="推定", basis="inference", links=[]),
                        dict(statement="手掛かり付き", basis="inference", links=[("a.md", "attachments/1/a.md")])],
                pages=[row, dict(row, title=None, search=True, used=False, prior="acquire_server_error")],
                failed=[dict(url="https://stats.example.go.jp/gone", query=None, source="gov-stats",
                             description="ページが見つからない", reason="acquire_not_found", http_status=404, attempt=1),
                        dict(url=None, query="人口", source="gov-stats", description="時間内に応答がなかった",
                             reason="acquire_timeout", http_status=None, attempt=2)])


TASK = dict(request="問い", scope=None, effort="standard", format="report")
DECISION = dict(action="answer", answer="回答", open_questions=[])


def render(data):
    return render_report(TASK, DECISION, [dict(note="表", status=None, links=[])], "cycles/1/slices/r/decision.md", data)


class AcquiredReportTests(TestCase):
    def test_6a20_sections_in_order_with_exact_lines(self):  # 6A-20
        text = render(acquired())
        self.assertEqual([l for l in text.splitlines() if l.startswith("#")], [
            "# 調査報告", "## 依頼条件", "## 回答", "## 主張と根拠", "## 根拠", "## 取得した資料",
            "## 取得できなかった資料", "## 未確認点", "## 記録"])
        self.assertIn(f"- 区分: answered\n- 資料の取得: 情報源一覧 {'b' * 64}、開始 2026-01-01T00:00:00Z\n\n## 回答", text)
        self.assertIn("## 主張と根拠\n\n- [事実] 人口は100人 — [取得「人口表」](fetches/f1/result.md)\n"
                      "- [事実・裏付けなし] 根拠なし\n- [推定] 推定\n"
                      "- [推定] 手掛かり付き — 手掛かり: [a.md](../../attachments/1/a.md)\n\n## 根拠", text)
        first = ("1. [人口表](fetches/f1/result.md) — https://stats.example.go.jp/table、取得 2026-01-01T00:00:00Z、"
                 f"HTTP 200、本文 SHA-256 {'a' * 64}、根拠に使用: はい、先の試行の失敗: なし")
        second = ("2. [https\\:\\/\\/stats\\.example\\.go\\.jp\\/table](fetches/f1/result.md) — https://stats.example.go.jp/table、"
                  f"取得 2026-01-01T00:00:00Z、HTTP 200、本文 SHA-256 {'a' * 64}、検索結果（根拠に使わない）、"
                  "先の試行の失敗: acquire_server_error")
        self.assertIn(f"## 取得した資料\n\n{first}\n{second}\n\n## 取得できなかった資料\n\n", text)
        self.assertIn("- https://stats.example.go.jp/gone — ページが見つからない（acquire_not_found、HTTP 404、試行 1回）\n"
                      "- 検索「人口」（gov-stats） — 時間内に応答がなかった（acquire_timeout、HTTP なし、試行 2回）\n\n## 未確認点", text)

    def test_unused_page_and_empty_lists(self):
        data = acquired(used=False)
        data.update(claims=[], pages=[dict(data["pages"][0])], failed=[])
        text = render(data)
        self.assertIn("根拠に使用: いいえ", text)
        self.assertIn("## 取得できなかった資料\n\nなし\n\n## 未確認点", text)
        data.update(pages=[])
        self.assertIn("## 主張と根拠\n\nなし\n\n## 根拠", render(data))
        self.assertIn("## 取得した資料\n\nなし\n\n", render(data))

    def test_limited_report_has_no_claims(self):
        text = render_report(TASK, dict(action="stop", stop_reason="不足", open_questions=[]), [],
                             "cycles/1/slices/r/decision.md", acquired())
        self.assertIn("## 主張と根拠\n\nなし\n\n## 根拠", text)

    def test_same_records_same_bytes(self):  # 6A-20
        first, second = render(acquired()).encode(), render(acquired()).encode()
        self.assertEqual(first, second)
        self.assertNotIn(b"\r", first)
        self.assertTrue(first.endswith(b"\n"))

    def test_hostile_page_strings_cannot_add_markup(self):  # titles and URLs come from the web
        hostile = "x](http://evil.example/)\n# 偽見出し\r\n- [y](http://evil.example/) ## H\u0085<http://evil.example/> `c` *d* _e_‮"
        url = "https://stats.example.go.jp/a b\n# H\n[z](http://evil.example/)_"
        data = acquired(title=hostile, final_url=url)
        data["claims"][0]["links"] = [(page_label(hostile, url), "cycles/1/fetches/f1/result.md")]
        data["failed"].append(dict(data["failed"][0], url=url))
        data["failed"].append(dict(data["failed"][1], query="」\n# 偽\n[q](http://evil.example/)", source="a\nb"))
        text = render(data)
        self.assertEqual([l for l in text.splitlines() if l.startswith("#")], [
            "# 調査報告", "## 依頼条件", "## 回答", "## 主張と根拠", "## 根拠", "## 取得した資料",
            "## 取得できなかった資料", "## 未確認点", "## 記録"])
        self.assertEqual(len(text.splitlines()), len(render(acquired()).splitlines()) + 2)  # only the two added failures
        self.assertNotRegex(text, r"(?<!\\)\]\(http")
        self.assertNotRegex(text, r"(?<!\\)<http")
        self.assertNotRegex(text, "[\r \u0085‮]")
        for line in text.splitlines():
            self.assertFalse(line.startswith(("- [y]", "- [q]", "[z]")), line)
        for line in (l for l in text.splitlines() if l.startswith("1. ")):
            self.assertEqual(len(re.findall(r"(?<!\\)\]\(", line)), 1)  # only the report's own link
            self.assertIn("a%20b%20#%20H%20%5Bz%5D%28http://evil.example/%29%5F", line)  # the URL is percent-encoded
