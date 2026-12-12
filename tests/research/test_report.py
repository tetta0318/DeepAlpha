"""Check the report's byte contract across all effort and output settings."""

from itertools import product
from unittest import TestCase

from deepalpha.research import render_report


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
