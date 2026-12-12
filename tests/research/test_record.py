"""Verify decision.md and next.json content (3A-09)."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.parse import unquote
from uuid import uuid4
import re

from deepalpha.research import parse_decision, plan_next, render_decision_record

from support import FIXTURES, SLICE_ID, SOURCE_NAME, TASK_ID, fixture_text, thought_spec, visible

SPEC = thought_spec()
SHA = "a" * 64
LINK = re.compile(r"\[([^\]]*)\]\(([^)]*)\)")


def accept(name, ids=()):
    decision = parse_decision(fixture_text(name), SPEC, visible(SPEC))
    plan = plan_next(SPEC, decision, artifact_sha256=SHA, child_slice_ids=ids)
    return decision, plan, render_decision_record(SPEC, decision, plan)


class RecordTests(TestCase):
    def test_spawn(self):  # 3A-09
        ids = [str(uuid4()), str(uuid4())]
        decision, plan, text = accept("spawn", ids)
        self.assertEqual(plan["children"][0]["slice_id"], ids[0])
        self.assertEqual(plan["children"][1]["parent_slice_id"], SLICE_ID)
        self.assertEqual(plan["children"][0]["inputs"], [f"attachments/1/{SOURCE_NAME}"])
        self.assertEqual(
            [c["key"] for c in plan["children"]], [c["key"] for c in decision["children"]])
        self.assertEqual({k: plan[k] for k in ("next_version", "task_id", "cycle", "slice_id", "action", "artifact_sha256")},
                         {"next_version": 1, "task_id": TASK_ID, "cycle": 1, "slice_id": SLICE_ID,
                          "action": "spawn", "artifact_sha256": SHA})
        self.assertTrue(text.startswith(f"# {decision['title']}\n"))
        self.assertIn(f"- 種類: 思考 / サイクル 1 / スライス {SLICE_ID}\n", text)
        self.assertIn("- 判断: 子の問いを作る\n", text)
        for heading in ("## 根拠", "## 未確認点", "## 次の行動"):
            self.assertIn(f"\n{heading}\n", text)
        self.assertIn("1. 調査: ", text)
        self.assertIn("2. 思考: ", text)
        self.assertIn(f"   - スライスID: {ids[1]}", text)
        self.assertIn("   - 渡す資料: なし", text)

    def test_answer_root_and_child(self):  # 3A-09
        decision, plan, text = accept("answer")
        self.assertIsNone(plan["answer_to"])
        self.assertEqual(plan["answer"], decision["answer"])
        self.assertIn("- 判断: 問いに答える\n", text)
        self.assertIn(f"### 回答\n\n{decision['answer']}\n\n報告に進む。\n", text)
        parent = str(uuid4())
        child_spec = {**SPEC, "parent_slice_id": parent}
        child_plan = plan_next(child_spec, decision, artifact_sha256=SHA)
        self.assertEqual(child_plan["answer_to"], parent)
        self.assertIn("親の問いに返す。", render_decision_record(child_spec, decision, child_plan))

    def test_stop_and_none_markers(self):  # 3A-09
        decision, plan, text = accept("stop")
        self.assertIn("- 判断: 続行できない\n", text)
        self.assertIn(f"### 続行できない理由\n\n{decision['stop_reason']}\n", text)
        self.assertIsNone(plan["answer_to"])
        self.assertEqual(plan["stop_reason"], decision["stop_reason"])
        bare = {**decision, "evidence": [], "open_questions": []}
        text = render_decision_record(SPEC, bare, plan_next(SPEC, bare, artifact_sha256=SHA))
        self.assertIn("## 根拠\n- なし\n", text)
        self.assertIn("## 未確認点\n- なし\n", text)

    def test_links_point_to_existing_files(self):  # 3A-09
        ids = [str(uuid4()), str(uuid4())]
        with TemporaryDirectory() as directory:
            task = Path(directory)
            directory_of_record = task / "cycles" / "1" / "slices" / SLICE_ID
            directory_of_record.mkdir(parents=True)
            (task / "attachments" / "1").mkdir(parents=True)
            (task / "attachments" / "1" / SOURCE_NAME).write_bytes(
                (FIXTURES / SOURCE_NAME).read_bytes())
            (directory_of_record / "brief.md").write_text("brief", encoding="utf-8")
            for name in ("spawn", "answer", "stop"):
                text = accept(name, ids if name == "spawn" else ())[2]
                links = LINK.findall(text)
                self.assertTrue(links)
                for label, target in links:
                    self.assertEqual(label, SOURCE_NAME)
                    resolved = (directory_of_record / unquote(target)).resolve()
                    self.assertTrue(resolved.is_file() and resolved.is_relative_to(task.resolve()))
            decision = {**accept("answer")[0], "evidence": [{"source": SPEC["inputs"][0]["path"], "note": "n"}]}
            text = render_decision_record(SPEC, decision, plan_next(SPEC, decision, artifact_sha256=SHA))
            label, target = LINK.findall(text)[0]
            self.assertEqual(label, "目的・問いの資料")
            self.assertTrue((directory_of_record / target).resolve().is_file())

    def test_plan_rejects_bad_arguments(self):
        decision = parse_decision(fixture_text("spawn"), SPEC, visible(SPEC))
        for ids in ([], [str(uuid4())], ["x", "y"], [SLICE_ID, str(uuid4())]):
            with self.subTest(ids=ids), self.assertRaises(ValueError):
                plan_next(SPEC, decision, artifact_sha256=SHA, child_slice_ids=ids)
        same = str(uuid4())
        with self.assertRaises(ValueError):
            plan_next(SPEC, decision, artifact_sha256=SHA, child_slice_ids=[same, same])
        with self.assertRaises(ValueError):
            plan_next(SPEC, decision, artifact_sha256="ABC", child_slice_ids=[same, str(uuid4())])
