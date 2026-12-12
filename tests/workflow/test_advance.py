"""Exercise question-tree progression, durable recovery and input isolation in fresh processes."""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario, put, read


class AdvanceTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        root = self.tmp / "run"
        root.mkdir()
        self.case = Scenario(root)
        self.case.submit()
        self.root = self.case.root_id

    def spawn(self, sid, *children):
        case = self.case
        case.complete(sid, "spawn", children)
        case.advance()
        return [case.node(question)["slice_id"] for _, question, _ in children]

    def result(self, question):
        case = self.case
        return (case.directory / case.node(question)["result_path"]).read_text()

    def test_three_levels_answer(self):  # 3B-01, 02
        case = self.case
        thought, = self.spawn(self.root, ("thought", "Branch?", 1))
        leaf, = self.spawn(thought, ("research", "Leaf?", 1))
        case.complete(leaf, "spawn", [("thought", "Ignored?", None)])
        case.advance()
        resumed = case.node("Branch?")["slice_id"]
        case.complete(resumed, "answer")
        case.advance()
        case.complete(case.node("Root?")["slice_id"], "answer")
        report = json.loads(case.advance().stdout)
        self.assertEqual((report["status"], report["node_count"]), ("answered", 3))
        for question in ("Branch?", "Root?"):
            self.assertEqual(case.node(question)["round"], 2)
        result = self.result("Root?")
        for fragment in ("Root?", "Final answer", case.node("Branch?")["result_path"]):
            self.assertIn(fragment, result)
        outline = (case.cycle / "tree.md").read_text()
        links = re.findall(r"^( *)- .*?\]\(([^)]+)\)", outline, re.M)
        self.assertEqual([len(spaces) for spaces, _ in links], [0, 2, 4])
        for _, path in links:
            self.assertTrue((case.cycle / path).is_file())
        for question in ("Root?", "Branch?"):
            node = case.node(question)
            summary = case.cycle / "summaries" / (node["node_id"] + ".md")
            link = re.search(r"\[result\.md\]\(([^)]+)\)", summary.read_text())
            self.assertEqual((summary.parent / link[1]).resolve(), case.directory / node["result_path"])
        self.assertEqual(case.node("Leaf?")["children"], [])

    def test_research_from_previous_result(self):  # 3B-04, 05
        case = self.case
        first, = self.spawn(self.root, ("research", "First?", 1))
        case.complete(first)
        case.advance()
        second_round = case.node("Root?")["slice_id"]
        second, = self.spawn(second_round, ("research", "Follow-up?", -1))
        node = case.node("Follow-up?")
        self.assertEqual(node["depends_on"], [first])
        self.assertEqual(node["parent_node_id"], self.root)
        record = case.submission(second)
        self.assertEqual(record["submission"]["payload"]["goal"], "Follow-up?\nMeasure\nCite evidence")
        source, = record["submission"]["payload"]["sources"]
        self.assertEqual((case.staged / source).read_text(), self.result("First?"))
        case.complete(second)
        case.advance()
        latest = case.node("Root?")
        self.assertEqual(latest["round"], 3)
        inputs = read(case.cycle / "slices" / latest["slice_id"] / "spec.json")["inputs"]
        paths = [i["path"] for i in inputs]
        self.assertEqual(paths[-3:], [f"cycles/1/slices/{second_round}/decision.md",
                                      case.node("First?")["result_path"], node_path(second)])
        self.assertEqual([i["role"] for i in inputs[-2:]], ["child_result"] * 2)
        self.assertNotIn(f"cycles/1/slices/{self.root}/decision.md", paths)
        case.complete(latest["slice_id"], "answer")
        self.assertEqual(json.loads(case.advance().stdout)["status"], "answered")

    def test_recovery_and_concurrent_registration(self):  # 3B-07
        case = self.case
        case.complete(self.root, "spawn", [("research", "Leaf?", 1)])
        for point, code in [("applied", 91), ("prepared", 92), ("accepted", 1)]:
            result = case.advance(stop=point, check=False)
            self.assertEqual(result.returncode, code, result.stderr)
            self.assertEqual(len(case.state["nodes"]), 2)
            self.assertEqual(case.state["applied_decisions"], [self.root])
            self.assertEqual(len(case.state["slices"]), 1 if point == "applied" else 2)
        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(lambda _: case.advance(), range(2)))
        self.assertEqual(sum(len(json.loads(r.stdout)["registered_slices"]) for r in results), 1)
        leaf = case.node("Leaf?")["slice_id"]
        case.complete(leaf)
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(lambda _: case.advance(), range(2)))
        state = case.state
        self.assertEqual(len(state["nodes"]), 2)
        self.assertEqual(len(state["slices"]), 3)
        queue = read(case.root / "queue.json")
        self.assertEqual(set(queue), {s["idempotency_key"] for s in state["slices"]})
        self.assertEqual(case.node("Root?")["round"], 2)

    def test_retry_wait_cancel_and_resume(self):  # 3B-08, 09
        case = self.case
        research, thought, cancelled, waiting = self.spawn(
            self.root, ("research", "Research?", 1), ("thought", "Thought?", 1),
            ("research", "Cancelled?", 1), ("thought", "Waiting?", None))
        case.status(research, "expired")
        case.complete(thought, "invalid")
        case.status(cancelled, "cancelled")
        case.advance()
        for sid, name in ((research, "Research?"), (thought, "Thought?")):
            attempts = [s for s in case.state["slices"] if s["node_id"] == sid]
            self.assertEqual([s["attempt"] for s in attempts], [1, 2])
            self.assertEqual(attempts[0]["input_sha256"], attempts[1]["input_sha256"])
            retry = case.node(name)["slice_id"]
            self.assertNotEqual(retry, sid)
            base = case.cycle / "slices"
            self.assertEqual(read(base / retry / "spec.json"), {**read(base / sid / "spec.json"), "slice_id": retry})
            if sid == thought:
                self.assertEqual((base / sid / "brief.md").read_bytes(), (base / retry / "brief.md").read_bytes())
                case.complete(retry, "invalid")
            else:
                case.status(retry, "failed")
        self.assertEqual(case.node("Cancelled?")["attempt"], 1)
        case.status(waiting, "active", revision=1)
        case.advance()
        self.assertEqual(case.node("Root?")["status"], "waiting_children")
        self.assertIn("decision_schema_invalid", self.result("Thought?"))
        self.assertIn("fixture reason", self.result("Research?"))
        self.assertIn("cancelled", self.result("Cancelled?"))
        case.complete(waiting, "stop")
        case.advance()
        root = case.node("Root?")
        self.assertEqual(root["round"], 2)
        sources = case.submission(root["slice_id"])["submission"]["payload"]["sources"]
        self.assertIn("Missing evidence", (case.staged / sources[-1]).read_text())
        case.complete(root["slice_id"], "stop")
        self.assertEqual(json.loads(case.advance().stdout)["status"], "stopped")

    def test_invalid_artifact_preserves_attempt(self):
        case = self.case
        case.status(self.root, "succeeded")
        self.assertEqual(case.advance(check=False).returncode, 1)
        self.assertEqual(len(case.state["slices"]), 1)
        self.assertEqual(case.node("Root?")["status"], "running")
        case.complete(self.root, "answer")
        self.assertEqual(json.loads(case.advance().stdout)["status"], "answered")

    def test_abandoned_dependency_reaches_parent(self):  # 3B-06
        case = self.case
        case.complete(self.root, "spawn", [("research", "First?", 1), ("research", "Blocked?", 1)])
        self.assertEqual(case.advance(stop="applied", check=False).returncode, 91)
        # Restore a pending dependency as in the transition fixture.
        state = case.state
        first = case.node("First?")["node_id"]
        blocked = case.node("Blocked?")["node_id"]
        state["nodes"][blocked]["depends_on"] = [first]
        put(case.cycle / "state.json", state)
        case.advance()
        case.status(first, "cancelled")
        case.advance()
        self.assertNotIn(blocked, [s["slice_id"] for s in case.state["slices"]])
        self.assertEqual(case.node("Blocked?")["status"], "abandoned")
        parent = case.submission(case.node("Root?")["slice_id"])
        staged = parent["submission"]["payload"]["sources"][-1]
        self.assertEqual((case.staged / staged).read_text(), self.result("Blocked?"))
        self.assertIn(first, self.result("Blocked?"))

    def test_repeated_answered_question_stalls(self):  # 3B-12
        case = self.case
        child = ("research", "Leaf?", 1)
        leaf, = self.spawn(self.root, child)
        case.complete(leaf)
        case.advance()
        case.complete(case.node("Root?")["slice_id"], "spawn", [child])
        outcome = json.loads(case.advance().stdout)
        self.assertEqual(outcome, {"status": "stalled", "node_count": 2, "registered_slices": []})
        self.assertIn("no_progress", self.result("Root?"))

    def test_resume_over_input_limit_stalls(self):  # 3B-12
        case = self.case
        attachments = ["--attach", str(case.source)] * 48
        case.task = case.cli("create", "Wide root?", *attachments).stdout.strip()
        case.directory = case.root / "data/tasks" / case.task
        case.cycle = case.directory / "cycles/1"
        case.submit()
        leaf, = self.spawn(case.root_id, ("research", "Leaf?", 1))
        case.complete(leaf)
        self.assertEqual(json.loads(case.advance().stdout)["registered_slices"], [])
        self.assertEqual(case.node("Wide root?")["status"], "stalled")
        self.assertIn("input_limit", self.result("Wide root?"))
        self.assertEqual(len(case.state["slices"]), 2)

    def test_3a_root_migration_and_resubmit(self):
        case = self.case
        record = case.submission(self.root)
        record.pop("input_bytes")
        record.pop("source_bytes")
        put(case.cycle / "submission.json", record)
        state = case.state
        state["slices"][0].pop("input_bytes")
        state["slices"][0].pop("input_sha256")
        put(case.cycle / "state.json", state)
        case.complete(self.root, "spawn", [("research", "Legacy child?", 1)])
        case.cli("collect", case.task, "--gleaner-command", str(FAKE))
        case.advance()
        self.snapshot_inputs(self.root)
        before = case.state
        case.submit()
        self.assertEqual(case.state, before)

    def snapshot_inputs(self, sid):
        case = self.case
        inputs = read(case.cycle / "slices" / sid / "spec.json")["inputs"]
        entry = next(s for s in case.state["slices"] if s["slice_id"] == sid)
        record = case.submission(sid)
        sources = record["submission"]["payload"]["sources"]
        blobs = [(case.staged / p).read_bytes() for p in sources]
        self.assertEqual(record["source_bytes"], dict(zip(sources, map(len, blobs))))
        total = sum(map(len, blobs))
        self.assertEqual((entry["input_bytes"], record["input_bytes"]), (total, total))
        self.assertEqual(record["source_sha256"], {p: hashlib.sha256(b).hexdigest() for p, b in zip(sources, blobs)})
        return inputs, entry["input_sha256"], total, blobs

    def test_other_branch_and_grandchild_input_isolation(self):  # 3B-03
        case = self.case
        left, right = self.spawn(self.root, ("thought", "Left?", 1), ("thought", "Right?", 2))
        leaf, = self.spawn(right, ("research", "Right leaf?", 1))
        checkpoint = self.tmp / "checkpoint"
        shutil.copytree(case.root, checkpoint)
        right_inputs, root_inputs = [], []
        for size in (0, 10, 100000):
            if size:
                shutil.rmtree(case.root)
                shutil.copytree(checkpoint, case.root)
                case.complete(left, "spawn", [("research", "Extra research?", 1)])
                case.advance(ids=[101])
                extra = case.node("Extra research?")["slice_id"]
                case.complete(extra, summary="X" * size)
                case.advance(ids=[102])
                case.complete(case.node("Left?")["slice_id"], "answer", source=1)
            else:
                case.complete(left, "answer", source=1)
            case.complete(leaf)
            case.advance(ids=[103])
            resumed = case.node("Right?")["slice_id"]
            right_inputs.append(self.snapshot_inputs(resumed))
            case.complete(resumed, "answer")
            case.advance(ids=[104])
            root_inputs.append(self.snapshot_inputs(case.node("Root?")["slice_id"]))
        self.assertEqual(right_inputs[0], right_inputs[1])
        self.assertEqual(right_inputs[0], right_inputs[2])
        self.assertEqual(root_inputs[1], root_inputs[2])


def node_path(sid):
    return f"cycles/1/slices/{sid}/result.md"
