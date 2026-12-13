"""Scale checks: the exception chain through digests (5B-07) and depth x width trees (5B-10)."""

import json
from pathlib import Path
import sys
import os
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deepalpha.workflow import advance_tree
from support import FAKE, read
from support.auto import Responder
from support.invariants import violations
from support.recovery import Driver
from support.scale import MARK, SENTENCE, cases, exception_script, level, scale_case, tree_script


class ExceptionChainTests(TestCase):
    def run_case(self, text):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        case = scale_case(tmp.name, text)
        driver = Driver(case, exception_script(case))
        driver.responder.material = ""
        for _ in range(300):
            done = driver.run("--max-steps", "1")
            if done.returncode in (0, 1):
                self.assertEqual(done.returncode, 0, done.stderr)
                return case
            driver.responder()
        self.fail("no end")

    def decision(self, case, sid):
        base = case.cycle / "slices" / sid
        return read((base if base.exists() else case.cycle) / "decision.json")["decision"]

    def slice_of(self, case, node, round_):
        return next(s for s in case.state["slices"] if s["node_id"] == node["node_id"] and s["round"] == round_)

    def chain(self, case, number):
        state = case.state
        nodes = state["nodes"]
        leaf = case.node(f"事例{number}?")
        branch, root = case.node("枝"), nodes[state["tree"]["root_node_id"]]
        leaf_result = leaf["result_path"]
        self.assertIn(SENTENCE, (case.directory / leaf_result).read_text())
        # Link 1: the digest of the group holding the leaf takes the leaf result and cites it.
        digest = next(n for n in nodes.values() if "digest_of" in n and leaf["node_id"] in n["digest_of"]["members"])
        self.assertEqual((digest["digest_of"]["level"], digest["digest_of"]["count"]), (1, 5))
        self.assertEqual(digest["digest_of"]["index"], (number - 1) // 10 + 1)
        self.assertTrue(any(p.endswith(leaf_result) for p, role, _ in case.inputs(digest["slice_id"])
                            if role == "material"))
        found = self.decision(case, digest["slice_id"])
        self.assertIn(SENTENCE, found["answer"])
        self.assertEqual([e["source"] for e in found["evidence"]], [leaf_result])
        # Link 2: the branch's round 6 takes the digest result and cites it.
        self.assertEqual(len(branch["children"]), 49)
        entry = self.slice_of(case, branch, 6)
        self.assertTrue(any(p.endswith(digest["result_path"]) for p, _, _ in case.inputs(entry["slice_id"])))
        found = self.decision(case, entry["slice_id"])
        self.assertIn(SENTENCE, found["answer"])
        self.assertEqual([e["source"] for e in found["evidence"]], [digest["result_path"]])
        # Link 3: the root's round 3 takes the branch result and cites it.
        entry = self.slice_of(case, root, 3)
        self.assertTrue(any(p.endswith(branch["result_path"]) for p, _, _ in case.inputs(entry["slice_id"])))
        found = self.decision(case, entry["slice_id"])
        self.assertIn(SENTENCE, found["answer"])
        self.assertEqual([e["source"] for e in found["evidence"]], [branch["result_path"]])
        # Link 4: the report answers with the sentence and its evidence reaches the attachment.
        answer, _, basis = case.cycle.joinpath("report.md").read_text().partition("## 根拠")
        self.assertIn(SENTENCE, answer.split("## 回答")[1])
        self.assertIn("attachments/1/report.md", basis.split("## 未確認点")[0])
        self.assertIn(f"[枝](slices/{branch['slice_id']}/result.md)", basis)

    def test_exception_reaches_report_through_digest(self):  # 5B-07
        case = self.run_case(cases(37))
        self.chain(case, 37)
        self.assertEqual(violations(case.root, case.directory), [])

    def test_position_is_not_known_to_the_scripts(self):  # 5B-07
        self.chain(self.run_case(cases(12)), 12)

    def test_control_without_exception_has_no_sentence(self):  # 5B-07
        case = self.run_case(cases(None))
        for path in case.cycle.rglob("decision.json"):
            self.assertNotIn(MARK, read(path)["decision"].get("answer", ""), path)
        report = (case.cycle / "report.md").read_text()
        self.assertNotIn(MARK, report.split("## 回答")[1].split("## 根拠")[0])
        self.assertEqual(violations(case.root, case.directory), [])


class TreeScaleTests(TestCase):
    def finish(self, case, respond):
        responder = Responder(case, respond, "")
        env = patch.dict(os.environ, {"LOCK_TASK": case.task})  # the fake Gleaner checks the task lock
        env.start()
        self.addCleanup(env.stop)
        for _ in range(400):
            advance_tree(case.root / "data", case.task, command=FAKE)
            if case.state["tree"]["status"] != "running":
                return
            responder()
        self.fail("tree did not end")

    def test_depth_and_width(self):  # 5B-10
        last = {}
        for depth in (1, 3, 5):
            for width in (1, 10, 49):
                with self.subTest(depth=depth, width=width), TemporaryDirectory() as tmp:
                    case = scale_case(tmp, "対象は中央館。\n")
                    case.submit()
                    self.finish(case, tree_script(case, depth, width))
                    last[depth, width] = self.check(case, depth, width)
        for depth in (3, 5):
            self.assertEqual({last[depth, w] for w in (1, 10, 49)}, {last[depth, 1]}, depth)

    def check(self, case, depth, width):
        state = case.state
        nodes = state["nodes"]
        root = nodes[state["tree"]["root_node_id"]]
        self.assertEqual((state["tree"]["status"], root["status"]), ("answered", "answered"))
        for entry in state["slices"]:
            record = case.submission(entry["slice_id"])
            self.assertLessEqual(len(entry["inputs"]), 50)
            self.assertEqual(entry["input_bytes"], sum(record["source_bytes"].values()))
        deepest = [n for n in nodes.values() if n["kind"] == "thought" and "digest_of" not in n
                   and level(state, n) == depth]
        self.assertEqual(len(deepest), 1)
        digests = [n for n in nodes.values() if "digest_of" in n]
        self.assertEqual(len(digests), 5 if width == 49 else 0)
        self.assertEqual({d["parent_node_id"] for d in digests}, {deepest[0]["node_id"]} if digests else set())
        self.assertEqual(len(deepest[0]["children"]), width)
        for node in nodes.values():
            if node["kind"] == "thought":
                self.assertIn("## 入力の大きさ", (case.cycle / "summaries" / f"{node['node_id']}.md").read_text())
        self.assertEqual(violations(case.root, case.directory), [])
        final = [s for s in state["slices"] if s["node_id"] == root["node_id"]][-1]
        return len(final["inputs"])
