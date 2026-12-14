"""Round-trip version 2 thoughts through the fake Gleaner (6A-12) and check version 2 digest specs."""

import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deepalpha.workflow import create_task, submit_task

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario, catalog_bytes, read
from support.fake_web import fixture_web

PAGE = {"type": "page", "source": "gov-stats", "url": "https://stats.example.go.jp/table"}


class V2Base(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        case = self.case = Scenario(Path(tmp.name))
        case.v2 = True
        case.task = create_task(case.root / "data", "夜間開館を試行する条件は？", attachments=[case.root / "short.md"])
        case.directory = case.root / "data/tasks" / case.task
        case.cycle = case.directory / "cycles/1"
        case.root_id = submit_task(
            case.root / "data", case.task, config=case.config, project_id="test", command=FAKE,
            kind="thought", purpose="single_cycle", catalog=catalog_bytes())["slice_id"]

    def spec(self, sid):
        return read(self.case.cycle / "slices" / sid / "spec.json")

    def brief(self, sid):
        return (self.case.cycle / "slices" / sid / "brief.md").read_text()

    def preliminary(self):
        case = self.case
        case.complete(case.root_id, "spawn", [("thought", "背景", 1)])
        case.advance()
        return case.node("背景")["slice_id"]


class ThoughtRoundTripTests(V2Base):
    def test_root_and_preliminary_are_version_2(self):  # 6A-12
        case = self.case
        root = self.spec(case.root_id)
        self.assertEqual(root["spec_version"], 2)
        self.assertIn("## 情報源", self.brief(case.root_id))
        started = case.state["single_cycle"]["acquisition"]["started_at"]
        self.assertIn(f"- 基準時刻: {started}（", self.brief(case.root_id))
        self.assertIn("## 事実の書き方\n\n- 資料の事実を書くときは、", self.brief(case.root_id))
        self.assertIn("`gov-stats`：政府統計の公開ページ", self.brief(case.root_id))
        pre = self.preliminary()
        spec = self.spec(pre)
        self.assertEqual((spec["spec_version"], spec["allowed_child_kinds"]), (2, ["research", "acquire"]))
        self.assertIn("## 情報源", self.brief(pre))
        self.assertIn(f"- 基準時刻: {started}（", self.brief(pre))
        self.assertIn("## 事実の書き方\n\n- 資料の事実を書くときは、", self.brief(pre))
        self.assertIn("decision_version\": 2", case.submission(pre)["submission"]["payload"]["goal"])
        directory = case.cycle / "slices" / case.root_id
        record, plan = read(directory / "decision.json"), read(directory / "next.json")
        self.assertEqual((record["decision_version"], record["decision"]["decision_version"]), (2, 2))
        self.assertEqual(plan["next_version"], 2)

    def test_acquire_child_is_stored_and_becomes_a_node(self):  # 6A-12, 6A-6
        case = self.case
        pre = self.preliminary()
        case.complete(pre, "spawn", [("acquire", "人口は？", None)])
        case.edit_decision(pre, lambda d, _: d["children"][0].update(request=PAGE))
        web = fixture_web(case.root, {PAGE["url"]: "<p>人口は多い</p>"})
        with patch.dict(os.environ, {"DEEPALPHA_WEB_FIXTURE": str(web)}):
            case.advance()
        directory = case.cycle / "slices" / pre
        record, plan = read(directory / "decision.json"), read(directory / "next.json")
        self.assertEqual((record["decision_version"], record["decision"]["decision_version"]), (2, 2))
        self.assertEqual(plan["next_version"], 2)
        self.assertEqual(plan["children"][0]["request"], PAGE)
        self.assertIn("取得：page https://stats.example.go.jp/table", (directory / "decision.md").read_text())
        state = case.state
        node = state["nodes"][case.node("背景")["node_id"]]
        self.assertEqual((node["status"], node["reason"]), ("waiting_children", None))
        self.assertEqual({n["kind"] for n in state["nodes"].values()}, {"thought", "acquire"})
        self.assertIn(pre, state["applied_decisions"])
        self.assertEqual(case.node("人口は？")["status"], "answered")

    def test_out_of_domain_request_is_rejected_and_retried(self):  # 6A-12
        case = self.case
        pre = self.preliminary()
        case.complete(pre, "spawn", [("acquire", "人口は？", None)])
        case.edit_decision(pre, lambda d, _: d["children"][0].update(
            request={**PAGE, "url": "https://evil.example.com/table"}))
        case.advance()
        collection = read(case.cycle / "slices" / pre / "collection.json")
        self.assertEqual((collection["status"], collection["decision_error"]["code"]),
                         ("rejected", "decision_request_invalid"))
        self.assertFalse((case.cycle / "slices" / pre / "decision.json").exists())
        node = case.node("背景")
        self.assertEqual((node["status"], node["attempt"]), ("running", 2))
        retry = self.spec(node["slice_id"])
        self.assertEqual((retry["spec_version"], retry["allowed_child_kinds"]), (2, ["research", "acquire"]))
        self.assertIn("## 情報源", self.brief(node["slice_id"]))

    def test_v1_decision_in_a_v2_cycle_is_rejected(self):  # 6A-12
        case = self.case
        pre = self.preliminary()
        case.complete(pre, "spawn", [("research", "条件は？", 1)])
        case.edit_decision(pre, lambda d, _: d.update(decision_version=1))
        case.advance()
        collection = read(case.cycle / "slices" / pre / "collection.json")
        self.assertEqual(collection["decision_error"]["code"], "decision_version_unsupported")


class DigestV2Tests(V2Base):
    def test_digest_node_of_a_v2_cycle_gets_a_v2_spec(self):  # 6A-12
        case = self.case
        pre = self.preliminary()
        made = []
        while len(made) < 49:
            batch = [f"C{i:02d}?" for i in range(len(made), min(49, len(made) + 10))]
            case.complete(pre, "spawn", [("research", q, 1) for q in batch])
            case.advance()
            made += [case.node(q) for q in batch]
            if len(made) < 49:
                for node in made[-len(batch):]:
                    case.complete(node["slice_id"])
                case.advance()
                pre = case.node("背景")["slice_id"]
        for node in made[-9:]:
            case.complete(node["slice_id"])
        case.advance()
        state = case.state
        digests = [n for n in state["nodes"].values() if "digest_of" in n]
        self.assertGreater(len(digests), 0)
        for node in digests:
            spec = self.spec(node["slice_id"])
            self.assertEqual((spec["spec_version"], spec["allowed_actions"], spec["allowed_child_kinds"]),
                             (2, ["answer"], []))
            self.assertNotIn("## 情報源", self.brief(node["slice_id"]))
            self.assertIn("decision_version\": 2", case.submission(node["slice_id"])["submission"]["payload"]["goal"])
            self.assertTrue(any("claims" in line for line in spec["completion"]))
