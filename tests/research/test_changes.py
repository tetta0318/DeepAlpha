"""Conclusion changes between two closed cycles (7B-01, 7B-02)."""

from unittest import TestCase

from deepalpha.research import render_changes

OLD_SHA, NEW_SHA, MAT_SHA = "a" * 64, "b" * 64, "c" * 64


def answer(text, questions=()):
    return {"action": "answer", "answer": text, "stop_reason": None, "open_questions": list(questions)}


def stop(reason, questions=()):
    return {"action": "stop", "answer": None, "stop_reason": reason, "open_questions": list(questions)}


def side(cycle, decision, sha, sid):
    return {"cycle": cycle, "slice_id": sid, "decision": decision, "report": {"path": f"cycles/{cycle}/report.md", "sha256": sha},
            "decision_path": f"cycles/{cycle}/slices/{sid}/decision.md"}


MATERIAL = {"path": "cycles/2/slices/s-new/review-source.md", "sha256": MAT_SHA, "name": "新資料"}


def render(old, new, material=None, old_sid="s-old", new_sid="s-new"):
    return render_changes(side(1, old, OLD_SHA, old_sid), side(2, new, NEW_SHA, new_sid), material)


class ChangeTests(TestCase):
    def test_7b01_changed_conclusion_and_questions(self):
        text = render(answer("未定", ["配置人数は？ 年度は？", "休館日は？"]),
                      answer("2名", ["年度は？", "祝日の扱いは？"]), MATERIAL)
        self.assertIn("- 旧: 未定\n- 新: 2名\n", text)
        self.assertIn("- 区分: answered（変更なし）", text)
        self.assertNotIn("変更なし」", text)
        self.assertNotIn("結論・未確認点に変更なし", text)
        self.assertIn("### 前だけ（解決した問い）\n\n- 配置人数は？\n- 休館日は？\n", text)
        self.assertIn("### 前と今の両方（残った問い）\n\n- 年度は？\n", text)
        self.assertIn("### 今だけ（新たな問い）\n\n- 祝日の扱いは？\n", text)
        self.assertIn(f"[第1周の報告](../1/report.md) — SHA-256 {OLD_SHA}", text)
        self.assertIn(f"[第2周の報告](report.md) — SHA-256 {NEW_SHA}", text)
        self.assertIn("(../1/slices/s-old/decision.md)", text)
        self.assertIn(f"[新資料](slices/s-new/review-source.md) — SHA-256 {MAT_SHA}", text)
        self.assertEqual(text, render(answer("未定", ["配置人数は？ 年度は？", "休館日は？"]),
                                      answer("2名", ["年度は？", "祝日の扱いは？"]), MATERIAL))
        self.assertTrue(text.endswith("\n") and "\r" not in text)

    def test_7b01_limited_to_answered_is_distinguished(self):
        text = render(stop("資料の範囲では判定不能"), answer("2名"))
        self.assertIn("- 区分: limited → answered", text)
        self.assertIn("- 旧: 資料の範囲では判定不能\n- 新: 2名\n", text)
        self.assertIn("区分 limited", text)
        self.assertIn("- 新資料: なし", text)

    def test_7b01_line_diff_keeps_order_and_unchanged_lines_out(self):
        text = render(answer("一行目\n二行目\n三行目"), answer("一行目\n二行目の修正\n三行目"))
        self.assertIn("- 旧: 二行目\n- 新: 二行目の修正\n", text)
        self.assertNotIn("旧: 一行目", text)
        self.assertNotIn("旧: 三行目", text)

    def test_7b02_only_material_and_slice_ids_change(self):
        old = answer("結論\r\n詳細", ["年度は？  ", "人数は？"])
        new = answer("結論  \n詳細\t", ["年度は？", "人数は？\r\n"])
        text = render(old, new, MATERIAL, "s-other", "s-third")
        self.assertIn("- 結論・未確認点に変更なし", text)
        self.assertNotIn("- 旧:", text)
        self.assertIn("### 前だけ（解決した問い）\n\nなし\n", text)
        self.assertIn("### 今だけ（新たな問い）\n\nなし\n", text)
        self.assertIn("s-other", text)
        self.assertIn("s-third", text)
        self.assertIn(f"SHA-256 {MAT_SHA}", text)

    def test_7b02_changed_wording_is_a_change_not_judged_as_same(self):
        text = render(answer("2名です"), answer("2名である"))
        self.assertNotIn("結論・未確認点に変更なし", text)
        self.assertIn("- 旧: 2名です\n- 新: 2名である\n", text)
