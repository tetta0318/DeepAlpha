"""Handoff text of a closed cycle (7A-03): size, excerpts, completeness and determinism."""

from unittest import TestCase

from deepalpha.research import HANDOFF_LIMIT, HandoffTooLarge, render_handoff

REPORT = {"path": "cycles/1/report.md", "sha256": "a" * 64, "kind": "answered"}
REF = {"path": "cycles/1/slices/s/decision.json", "sha256": "b" * 64}


def decision(**changes):
    base = {"action": "answer", "title": "夜間開館", "answer": "結" * 5000,
            "open_questions": [f"{i:02d}" + "問" * 498 for i in range(20)],
            "evidence": [{"source": f"attachments/1/{i}.md", "note": "根" * 300} for i in range(5)]}
    return {**base, **changes}


def render(**changes):
    return render_handoff(cycle=1, report=REPORT, decision_ref=REF, decision=decision(**changes))


class HandoffTests(TestCase):
    def test_7a03_excerpts_limits_and_references(self):
        text = render()
        self.assertLessEqual(len(text.encode("utf-8")), HANDOFF_LIMIT)
        self.assertIn("結" * 2000, text)
        self.assertNotIn("結" * 2001, text)
        self.assertIn("全5000字のうち先頭2000字", text)
        for i in range(20):  # every open question, none dropped
            self.assertIn(f"{i + 1}. {i:02d}" + "問" * 498, text)
        self.assertIn("根" * 200, text)
        self.assertNotIn("根" * 201, text)
        self.assertEqual(text.count("attachments/1/"), 3)
        self.assertIn("全5件のうち2件", text)
        self.assertIn("a" * 64, text)
        self.assertIn("b" * 64, text)
        self.assertIn("終端判断: cycles/1/slices/s/decision.json", text)
        self.assertNotIn("\r", text)

    def test_7a03_is_deterministic_and_short_inputs_have_no_marker(self):
        self.assertEqual(render(), render())
        short = render(answer="短い", open_questions=[], evidence=[{"source": "attachments/1/x.md", "note": "n"}])
        self.assertNotIn("省略", short)
        self.assertIn("なし", short)

    def test_7a03_stop_reason_is_used_for_a_stopped_root(self):
        text = render(action="stop", stop_reason="止" * 10, answer=None)
        self.assertIn("## 停止理由", text)
        self.assertIn("止" * 10, text)

    def test_7a03_oversize_is_refused(self):
        with self.assertRaises(HandoffTooLarge):
            render_handoff(cycle=1, report=REPORT, decision_ref={**REF, "path": "p" * 70000}, decision=decision())
