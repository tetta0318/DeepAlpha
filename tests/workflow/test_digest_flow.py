"""Exercise digest nodes through advance, results, summaries and recovery in fresh processes (5B-05 to 5B-13)."""

import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import Scenario, read
from support.invariants import violations
from support.auto import script
from support.recovery import Driver, collectable, read_state, reference_case

GROUPS = [10, 10, 10, 10, 9]


class DigestFlowBase(TestCase):
    def make(self, factory=reference_case):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        case = factory(Path(tmp.name))
        case.submit()
        return case

    def spawn(self, case, parent, kind, count):
        """Give ``parent`` ``count`` children over rounds of at most 10; answer all but the last advance."""
        sid, made = parent["slice_id"] if "slice_id" in parent else parent, []
        action = "answer" if kind == "thought" else None
        while len(made) < count:
            batch = [f"C{i:02d}?" for i in range(len(made), min(count, len(made) + 10))]
            case.complete(sid, "spawn", [(kind, q, 1) for q in batch])
            case.advance()
            made += [case.node(q) for q in batch]
            if len(made) < count:
                for node in made[-len(batch):]:
                    case.complete(node["slice_id"], action)
                case.advance()
                sid = next(n for n in case.state["nodes"].values() if n["node_id"] == (
                    parent["node_id"] if isinstance(parent, dict) else case.state["tree"]["root_node_id"]))["slice_id"]
        return made

    def digests(self, case, node_id):
        state = case.state
        return [state["nodes"][d] for d in state["nodes"][node_id].get("digests", [])]

    def results(self, case, node):
        return (case.directory / node["result_path"]).read_text()

    def answer_all(self, case, nodes, action=None):
        for node in nodes:
            case.complete(node["slice_id"], action)
        return case.advance()

    def inputs_of(self, case, sid):
        return next(s for s in case.state["slices"] if s["slice_id"] == sid)["inputs"]


class DigestPlanTests(DigestFlowBase):
    def planned(self, case):
        children = self.spawn(case, case.root_id, "research", 49)
        return case.node("夜間開館は？"), children

    def test_digests_replace_children_in_resume(self):  # 5B-05
        case = self.make()
        root, children = self.planned(case)
        self.answer_all(case, children[-9:])
        for node in children[:-9]:
            self.assertEqual(case.state["nodes"][node["node_id"]]["status"], "answered")
        digests = self.digests(case, root["node_id"])
        state = case.state
        self.assertEqual([d["digest_of"]["count"] for d in digests], [5] * 5)
        self.assertEqual([len(d["digest_of"]["members"]) for d in digests], GROUPS)
        self.assertEqual(len(state["nodes"][root["node_id"]]["children"]), 49)
        self.assertEqual(state["nodes"][root["node_id"]]["status"], "waiting_children")
        for d in digests:
            self.assertEqual((d["depends_on"], d["slice_id"]), ([], d["node_id"]))
        self.answer_all(case, digests, "answer")
        state = case.state
        resumed = state["nodes"][root["node_id"]]
        self.assertEqual(resumed["round"], 6)
        entry = next(s for s in state["slices"] if s["slice_id"] == resumed["slice_id"])
        self.assertEqual(len([i for i in entry["inputs"] if i["role"] == "child_result"]), 5)
        child_paths = {state["nodes"][c]["result_path"] for c in resumed["children"]}
        self.assertFalse(child_paths & {i["path"] for i in entry["inputs"]})
        for digest, group in zip(digests, GROUPS):
            text = self.results(case, state["nodes"][digest["node_id"]])
            tail = text.split("## まとめた結果")[-1].strip().splitlines()
            members = [state["nodes"][m]["result_path"] for m in digest["digest_of"]["members"]]
            self.assertEqual(len(tail), group)
            self.assertEqual([line.removeprefix("- ") for line in tail], members)
        self.assertEqual(violations(case.root, case.directory, final="partial"), [])

    def test_crash_points_keep_one_slice_per_digest(self):  # 5B-09
        points = ["advance.digests_planned", "advance.files_prepared#1", "advance.prepared#1", "advance.enqueued#1"]
        for point in points:
            with self.subTest(point=point):
                case = self.make()
                children = self.spawn(case, case.root_id, "research", 49)
                for node in children[-9:]:
                    case.complete(node["slice_id"])
                self.assertEqual(case.advance(check=False, stop_at=point).returncode, 86)
                case.advance()
                digests = self.digests(case, case.state["tree"]["root_node_id"])
                self.assertEqual(len(digests), 5)
                for d in digests:
                    mine = [s for s in case.state["slices"] if s["node_id"] == d["node_id"]]
                    self.assertEqual([(s["slice_id"], s["round"], s["attempt"]) for s in mine],
                                     [(d["node_id"], 1, 1)])
                self.answer_all(case, digests, "answer")
                self.assertEqual(violations(case.root, case.directory, final="partial"), [])
                keys = read(case.root / "queue.json")
                self.assertEqual(len(keys), len([s for s in case.state["slices"] if s.get("gleaner_task_id")]))


class DigestFailureTests(DigestFlowBase):
    def test_failed_digest_under_a_branch(self):  # 5B-08
        case = self.make()
        case.complete(case.root_id, "spawn", [("thought", "枝?", 1)])
        case.advance()
        branch = case.node("枝?")
        made = self.spawn(case, branch, "research", 49)
        for node in made[-9:]:
            case.complete(node["slice_id"])
        case.advance()
        digests = self.digests(case, branch["node_id"])
        for d in digests[1:]:
            case.complete(d["slice_id"], "answer")
        case.advance()
        for _ in range(2):
            case.status(case.state["nodes"][digests[0]["node_id"]]["slice_id"], "failed")
            case.advance()
        case.advance()
        state = case.state
        self.assertEqual(state["nodes"][branch["node_id"]]["status"], "stalled")
        self.assertEqual(state["nodes"][digests[0]["node_id"]]["status"], "failed")
        self.assertEqual(state["tree"]["status"], "running")
        self.assertEqual(state["nodes"][state["tree"]["root_node_id"]]["round"], 2)
        self.assertIn("digest_failed", (case.directory / state["nodes"][branch["node_id"]]["result_path"]).read_text())
        self.assertEqual(violations(case.root, case.directory, final="partial"), [])


class DigestMixedTests(DigestFlowBase):
    def test_mixed_group(self):  # 5B-13(a)
        case = self.make()
        made = self.spawn(case, case.root_id, "thought", 49)
        last = made[-9:]
        for i, node in enumerate(last):
            if i == 0:
                case.status(node["slice_id"], "failed")
            else:
                case.complete(node["slice_id"], "stop" if i < 3 else "answer")
        case.advance()
        case.status(case.state["nodes"][last[0]["node_id"]]["slice_id"], "failed")
        case.advance()
        state = case.state
        root_id = state["tree"]["root_node_id"]
        digests = self.digests(case, root_id)
        self.assertEqual(len(digests), 5)
        statuses = {state["nodes"][c]["status"] for c in state["nodes"][root_id]["children"]}
        self.assertTrue({"failed", "stopped"} <= statuses)
        for d in digests:
            self.assertEqual((d["depends_on"], d["children"]), ([], []))
            entry = next(s for s in state["slices"] if s["slice_id"] == d["slice_id"])
            for member in d["digest_of"]["members"]:
                self.assertIn(state["nodes"][member]["result_path"], [i["path"] for i in entry["inputs"]])
        for d in digests:
            case.complete(d["slice_id"], "answer")
        case.advance()
        state = case.state
        self.assertNotIn("abandoned", {state["nodes"][d["node_id"]]["status"] for d in digests})
        failed_digest = next(d for d in digests if last[0]["node_id"] in d["digest_of"]["members"])
        text = self.results(case, state["nodes"][failed_digest["node_id"]])
        self.assertIn(state["nodes"][last[0]["node_id"]]["result_path"], text)
        self.assertEqual(violations(case.root, case.directory, final="partial"), [])

    def test_old_input_limit_stall_is_left_alone(self):  # 5B-13(b)
        from deepalpha.workflow import tree
        from deepalpha.workspace import load_state, save_state, write_result
        case = self.make()
        children = self.spawn(case, case.root_id, "research", 10)
        state = load_state(case.directory, 1)
        root_id = state["tree"]["root_node_id"]
        state = tree.stall(state, root_id, "input_limit")
        state["nodes"][root_id]["result_sha256"] = write_result(case.directory, state["nodes"][root_id])
        save_state(case.directory, state)
        for node in children:
            case.complete(node["slice_id"])
        case.advance(check=False)
        after = case.state["nodes"][root_id]
        self.assertEqual({k: after.get(k) for k in state["nodes"][root_id]}, state["nodes"][root_id])
        self.assertNotIn("digests", after)
        self.assertEqual(len(case.state["nodes"]), 11)


class WideScenario(Scenario):
    """38 attachments; the root's preliminary child must take all of them."""

    def complete(self, sid, action=None, children=(), **options):
        super().complete(sid, action, children, **options)
        if sid != self.root_id or action != "spawn":
            return
        external = self.submission(sid)["gleaner_task_id"]
        path = self.root / "artifacts" / external / "result.json"
        record = read(path)
        decision = json.loads(record["fields"]["decision_json"])
        refs = self.submission(sid)["submission"]["payload"]["sources"]
        decision["children"][0]["inputs"] = refs[1:39]
        record["fields"]["decision_json"] = json.dumps(decision)
        path.write_text(json.dumps(record))


def wide_case(root):
    """A single-cycle task with 38 attachments, so the root has A = 38."""
    case = Scenario(Path(root))
    case.__class__ = WideScenario
    files = []
    for i in range(38):
        path = case.root / f"a{i:02d}.md"
        path.write_text(f"対象は中央館。{i}")
        files += ["--attach", str(path)]
    case.task = case.cli("create", "夜間開館は？", *files).stdout.strip()
    case.directory = case.root / "data/tasks" / case.task
    case.cycle = case.directory / "cycles/1"
    return case


def planned(wide, failing=None):
    """A respond function: ten branches under the root (wide), or one branch with 49 leaves."""
    def respond(state, node, material):
        if "digest_of" in node:
            return ("fail" if node["digest_of"]["index"] == failing else "answer"), (), "", None
        root = node["node_id"] == state["tree"]["root_node_id"]
        if root and node["round"] == 2:
            names = [f"枝{i:02d}" for i in range(10)] if wide else ["枝"]
            return "spawn", [("thought", name, 1) for name in names], "", None
        if node["question"] == "枝" and not wide:
            first = (node["round"] - 1) * 10
            if first < 49:
                return "spawn", [("research", f"葉{i:02d}", 1) for i in range(first, min(49, first + 10))], "", None
            return "answer", (), "", "結論: 中央館。"
        return script(state, node, material)
    return respond


class DigestRunTests(DigestFlowBase):
    def tmp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def drive(self, case, respond, expose=None):
        driver = Driver(case, respond)
        for _ in range(300):
            done = driver.run("--max-steps", "1", stop_at=expose(case) if expose else "")
            if done.returncode in (0, 1):
                return driver, done
            driver.responder()
        raise AssertionError("no end")

    def test_failed_digest_stalls_root_and_recovers(self):  # 5B-08
        case = wide_case(self.tmp())
        seen = []

        def expose(case):
            state = read_state(case)
            root = state.get("nodes", {}).get(state.get("tree", {}).get("root_node_id"), {})
            digests = [state["nodes"][d] for d in root.get("digests", [])]
            if not digests or root["status"] != "waiting_children":
                return ""
            if all(d["status"] in ("answered", "failed") for d in digests):
                if "ingest" not in seen or "stall" in seen:
                    return ""
                seen.append("stall")
                return "advance.result_written"
            failing = next(d for d in digests if d["digest_of"]["index"] == 2)
            retry = [s for s in state["slices"] if s["node_id"] == failing["node_id"]]
            if len(retry) == 2 and collectable(case) and "ingest" not in seen:
                seen.append("ingest")
                return "advance.ingested#1"
            return ""

        driver, done = self.drive(case, planned(True, failing=2), expose)
        self.assertEqual(seen[:2], ["ingest", "stall"])
        self.assertEqual(done.returncode, 1, done.stderr)
        state = case.state
        root = state["nodes"][state["tree"]["root_node_id"]]
        failed = [d for d in self.digests(case, root["node_id"]) if d["status"] == "failed"]
        self.assertEqual(([d["digest_of"]["index"] for d in failed], root["status"], state["tree"]["status"]),
                         ([2], "stalled", "stalled"))
        self.assertEqual(state["single_cycle"]["status"], "active")
        self.assertEqual(list(case.directory.rglob("report.md")), [])
        result = case.directory / root["result_path"]
        first = result.read_bytes()
        self.assertIn("digest_failed", first.decode())
        self.assertEqual(hashlib.sha256(first).hexdigest(), root["result_sha256"])
        self.assertEqual(driver.run("--max-steps", "1").returncode, 1)
        self.assertEqual(result.read_bytes(), first)
        self.assertEqual(violations(case.root, case.directory, final="abnormal"), [])

    def test_wide_root_digests_before_summary(self):  # 5B-11
        case = wide_case(self.tmp())
        driver, done = self.drive(case, planned(True))
        self.assertEqual(done.returncode, 0, done.stderr)
        state = case.state
        root = state["nodes"][state["tree"]["root_node_id"]]
        digests = self.digests(case, root["node_id"])
        groups = [d["digest_of"] for d in digests]
        self.assertEqual([(g["level"], g["index"], g["count"], len(g["members"])) for g in groups],
                         [(1, 1, 2, 6), (1, 2, 2, 5)])
        self.assertEqual(len(root["children"]), 11)
        self.assertEqual(root["round"], 3)
        entry = next(s for s in state["slices"] if s["slice_id"] == root["slice_id"])
        self.assertEqual(len(entry["inputs"]), 42)
        paths = [i["path"] for i in entry["inputs"]]
        for d in digests:
            self.assertIn(d["result_path"], paths)
        for child in root["children"]:
            self.assertNotIn(state["nodes"][child]["result_path"], paths)
        report = (case.cycle / "report.md").read_text()
        self.assertIn("## 根拠", report)
        self.assertEqual(violations(case.root, case.directory), [])

    def test_branch_digests_report_and_index(self):  # 5B-06
        from deepalpha.workspace import regenerate_index
        case = reference_case(self.tmp())
        driver, done = self.drive(case, planned(False))
        self.assertEqual(done.returncode, 0, done.stderr)
        state = case.state
        branch = next(n for n in state["nodes"].values() if n["question"] == "枝")
        digests = self.digests(case, branch["node_id"])
        self.assertEqual([len(d["digest_of"]["members"]) for d in digests], GROUPS)
        report = (case.cycle / "report.md").read_text()
        evidence = report.split("## 根拠")[-1]
        self.assertIn("Evidence", evidence)
        self.assertIn("[枝]", evidence)
        self.assertIn("[report.md]", evidence)
        summary = (case.cycle / "summaries" / f"{branch['node_id']}.md").read_text()
        self.assertIn("## 中間まとめ", summary)
        self.assertIn("第1段 1/5（10件）", summary)
        digest = digests[0]
        digest_summary = (case.cycle / "summaries" / f"{digest['node_id']}.md").read_text()
        self.assertIn("## まとめた結果", digest_summary)
        self.assertNotIn("## 直接の子", digest_summary)
        member = state["nodes"][digest["digest_of"]["members"][0]]
        self.assertIn(member["result_path"].replace("cycles/1/", "../"), digest_summary)
        self.assertIn("中間まとめ（第1段 1/5、10件）", (case.cycle / "tree.md").read_text())
        before = {p: p.read_bytes() for p in [case.cycle / "tree.md", *(case.cycle / "summaries").glob("*.md")]}
        (case.cycle / "tree.md").unlink()
        for path in (case.cycle / "summaries").glob("*.md"):
            path.unlink()
        regenerate_index(case.directory, case.state)
        after = {p: p.read_bytes() for p in [case.cycle / "tree.md", *(case.cycle / "summaries").glob("*.md")]}
        self.assertEqual(before, after)
        for entry in state["slices"]:
            if entry["kind"] == "thought":
                self.assertIsNotNone(entry.get("input_bytes"))
        self.assertIn("## 入力の大きさ", summary)
        self.assertEqual(violations(case.root, case.directory), [])
