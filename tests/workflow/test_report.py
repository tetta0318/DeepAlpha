"""Close terminal single cycles built through real workflow entries with a fixed local fake."""

import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deepalpha.workflow import InvalidTaskRecord, close_cycle, create_task, submit_task
from deepalpha.workspace import ResultConflict

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario, put, read


class ReportTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        case = self.case = Scenario(Path(tmp.name))
        self.data = case.root / "data"
        case.source.write_text("対象は中央館。表の単位は千円。人数・費用は未測定。")
        case.task = create_task(self.data, "採算の順位は？", scope="中央館", format="ranking",
                                attachments=[case.source])
        case.directory = self.data / "tasks" / case.task
        case.cycle = case.directory / "cycles/1"
        case.root_id = submit_task(self.data, case.task, kind="thought", purpose="single_cycle",
                                   config=case.config, project_id="test", command=FAKE)["slice_id"]
        self.path = case.cycle / "report.md"

    def root(self):
        return self.case.state["nodes"][self.case.root_id]["slice_id"]

    def close(self):
        return close_cycle(self.data, self.case.task)

    def edit(self, sid, **fields):
        external = self.case.submission(sid)["gleaner_task_id"]
        path = self.case.root / "artifacts" / external / "result.json"
        result = read(path)
        decision = json.loads(result["fields"]["decision_json"])
        result["fields"]["decision_json"] = json.dumps({**decision, **fields})
        put(path, result)

    def plan(self):
        c = self.case
        c.complete(c.root_id, "spawn", [("thought", "前調査", 1)])
        c.advance()
        sid = c.node("前調査")["slice_id"]
        c.complete(sid, "spawn", [("research", "対象は？", 1)])
        c.advance()
        c.complete(c.node("対象は？")["slice_id"], summary="中央館。")
        c.advance()
        c.complete(c.node("前調査")["slice_id"], "answer")
        c.advance()
        return self.root()

    def stop(self):
        self.case.complete(self.plan(), "stop", source=1)
        self.case.advance()
        self.assertFalse(self.path.exists())

    def branches(self):
        c = self.case
        c.complete(self.plan(), "spawn", [("thought", "甲", 1), ("thought", "乙", 1)])
        c.advance()
        first, second = [c.node(q)["slice_id"] for q in ("甲", "乙")]
        c.complete(first, "answer")
        self.edit(first, answer="単位は円。")
        return second

    def test_resolve_conflict(self):
        c = self.case
        second = self.branches()
        c.complete(second, "answer")
        self.edit(second, answer="単位は千円。")
        c.advance()
        c.complete(self.root(), "spawn", [("research", "表の単位は？", 1)])
        c.advance()
        leaf = c.node("表の単位は？")
        self.assertEqual(leaf["inputs"], ["attachments/1/report.md"])
        c.advance()
        self.assertEqual(c.state["nodes"][c.root_id]["status"], "waiting_children")
        c.complete(leaf["slice_id"], summary="表の単位は千円。")
        c.advance()
        sid = self.root()
        self.assertEqual(c.state["nodes"][c.root_id]["round"], 4)
        inputs = read(c.cycle / "slices" / sid / "spec.json")["inputs"]
        self.assertEqual(inputs[-1]["path"], c.node("表の単位は？")["result_path"])
        c.complete(sid, "answer")
        self.edit(sid, answer="表の単位は千円。円という解釈を訂正する。")
        c.advance()
        self.assertEqual(self.close()["kind"], "answered")
        text = self.path.read_text()
        for expected in ("円という解釈を訂正する。", "[表の単位は？](slices/",
                         "[report.md](../../attachments/1/report.md)"):
            self.assertIn(expected, text)

    def test_insufficient_ranking(self):
        c = self.case
        second = self.branches()
        c.status(second, "cancelled")
        c.advance()
        sid = self.root()
        c.complete(sid, "answer")
        refs = c.submission(sid)["submission"]["payload"]["sources"]
        answer = "人数と費用が未測定のため、採算は比較不能。"
        self.edit(sid, answer=answer, open_questions=["人数と費用の測定値が必要。"],
                  evidence=[{"source": refs[-2], "note": "甲の確認"},
                            {"source": refs[-1], "note": "乙の状態"}])
        c.advance()
        self.close()
        text = self.path.read_text()
        self.assertEqual(text.split("## 回答\n\n")[1].split("\n\n## 根拠")[0], answer)
        self.assertIn("[甲](slices/", text)
        self.assertIn("[report.md](../../attachments/1/report.md)", text)
        self.assertIn("乙の状態 — 裏付けなし（failed）\n", text)
        self.assertNotIn(c.node("乙")["result_path"].removeprefix("cycles/1/"), text)

    def test_stop_and_recovery(self):
        self.stop()
        with patch("deepalpha.workflow.report.save_state", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.close()
        data = self.path.read_bytes()
        self.assertIn("判定不能\n\nMissing evidence", data.decode())
        self.assertIn("対象範囲: 中央館", data.decode())
        self.assertEqual(self.case.state["single_cycle"]["status"], "active")
        self.path.write_text("different")
        with self.assertRaises(ResultConflict):
            self.close()
        self.path.write_bytes(data)
        expected = dict(kind="limited", path="cycles/1/report.md", sha256=hashlib.sha256(data).hexdigest())
        self.assertEqual(self.close(), expected)
        state = self.case.state
        self.assertEqual(state["single_cycle"]["report"], expected)
        self.assertEqual(state["single_cycle"]["status"], "closed")
        context = self.case.directory / "context.md"
        context.unlink()
        self.assertEqual(self.close(), expected)
        self.assertIn("[report.md](cycles/1/report.md)", context.read_text())
        self.assertEqual(self.path.read_bytes(), data)
        self.assertEqual(list(self.case.cycle.parent.iterdir()), [self.case.cycle])
        self.path.write_text("different")
        with self.assertRaises(ResultConflict):
            self.close()
        self.assertEqual(self.case.state, state)
        self.assertEqual(self.path.read_text(), "different")
        self.path.unlink()
        with self.assertRaises(FileNotFoundError):
            self.close()
        self.assertFalse(self.path.exists())
        self.path.write_bytes(data)
        state["single_cycle"]["report"]["sha256"] = "0" * 64
        put(self.case.cycle / "state.json", state)
        with self.assertRaisesRegex(InvalidTaskRecord, "closed report"):
            self.close()
        self.assertEqual(self.case.state, state)

    def test_modified_decision(self):
        self.stop()
        (self.case.cycle / "slices" / self.root() / "decision.md").write_text("changed")
        self.assert_refused("decision.md")

    def assert_refused(self, reason):
        with self.assertRaisesRegex(InvalidTaskRecord, reason):
            self.close()
        self.assertFalse(self.path.exists())
        self.assertEqual(self.case.state["single_cycle"]["status"], "active")

    def test_failed_root(self):
        self.case.status(self.case.root_id, "cancelled")
        self.case.advance()
        self.assert_refused("failed")

    def test_unreachable_answer(self):
        sid = self.branches()
        self.case.complete(sid, "answer")
        self.case.advance()
        self.case.complete(self.root(), "answer", source=0)
        self.case.advance()
        self.assert_refused("stalled.*cycle_evidence_unreachable")

    def test_stalled_tree(self):
        self.case.complete(self.case.root_id, "spawn", [("thought", "甲", 1), ("thought", "乙", 1)])
        self.case.advance()
        self.assert_refused("stalled.*cycle_phase_invalid")
