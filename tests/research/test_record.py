"""Verify decision.md and next.json content (3A-09)."""

from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from urllib.parse import unquote
from uuid import uuid4
import re

from deepalpha.research import (
    child_spec, parse_decision, plan_next, render_brief, render_decision_record, thought_goal,
)

from support import (
    CONDITIONS, FIXTURES, REQUEST, SLICE_ID, SOURCE_NAME, TASK_ID, fixture_text, path_map, research_spec,
    thought_spec, visible,
)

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


class VersionTests(TestCase):
    IDS = ("33333333-3333-4333-8333-333333333333", "44444444-4444-4444-8444-444444444444")

    def test_version_one_output_is_pinned(self):  # 6A-08
        # Digests of the output before version 2 existed; saved v1 records must stay reproducible.
        paths = path_map(SPEC)
        records = []
        for name in ("spawn", "answer", "stop"):
            ids = self.IDS if name == "spawn" else ()
            decision, plan, text = accept(name, ids)
            records += [plan, text]
            if name == "spawn":
                records += [child_spec(c, task_id=TASK_ID, cycle=1) for c in plan["children"]]
        brief = next(iter(paths))
        guidance = [render_brief(SPEC, request=REQUEST, conditions=CONDITIONS, paths=paths),
                    thought_goal(SPEC, paths[brief])]
        digests = [sha256(json.dumps(value, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
                   for value in ([SPEC, research_spec()], records, guidance)]
        self.assertEqual(digests, [
            "7ac88cac0cf4bd5a52c938731626fe42976c55c48a458ef93626348cd54faab2",
            "e5e6503036edc7d183110d6fcf4161aa9e9ebf65140e0387c893d454e16aad1b",
            "81f157e9a26bf2fc9c8febac095c1b7c38a9b84eefb4b017cf306cf30269c494"])

    def test_version_two_requests_and_claims(self):  # 6A-08
        spec = {**SPEC, "spec_version": 2}
        child = {"kind": "acquire", "expected_output": "o", "completion_criteria": "c", "inputs": []}
        requests = [{"type": "page", "source": "docs", "url": "https://example.org/a"},
                    {"type": "search", "source": "docs", "query": "two words", "url": "https://example.org/f?q=x"}]
        base = {"title": "T", "reasoning": "R", "evidence": [], "open_questions": []}
        spawn = {**base, "action": "spawn", "children": [
            {**child, "key": key, "question": f"{key}?", "request": request}
            for key, request in zip("ab", requests)]}
        plan = plan_next(spec, spawn, artifact_sha256=SHA, child_slice_ids=self.IDS)
        self.assertEqual(plan["next_version"], 2)
        self.assertEqual([(c["slice_id"], c["request"]) for c in plan["children"]], list(zip(self.IDS, requests)))
        text = render_decision_record(spec, spawn, plan)
        self.assertIn("1. 取得: a?\n   - 取得：page https://example.org/a\n", text)
        self.assertIn("2. 取得: b?\n   - 取得：search「two words」（docs）\n", text)

        source = f"attachments/1/{SOURCE_NAME}"
        answer = {**base, "action": "answer", "answer": "A", "evidence": [{"source": source, "note": "n"}], "claims": [
            {"statement": "Seen\nhere", "basis": "fact", "sources": [source]},
            {"statement": "Guess", "basis": "inference", "sources": []}]}
        text = render_decision_record(spec, answer, plan_next(spec, answer, artifact_sha256=SHA))
        self.assertIn(f"## 主張\n- [事実] Seen here（根拠：{source}）\n- [推定] Guess\n\n## 根拠\n", text)
