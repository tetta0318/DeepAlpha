"""Exercise single-cycle progression against fixed artifacts and the stateful fake Gleaner."""

import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deepalpha.research import CatalogError
from deepalpha.workflow import (
    InvalidTaskRecord, SubmissionError, create_task, cycle_phase, evidence_reachable, submit_task,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario, catalog_bytes, put, read, snapshot

FIXTURE = Path(__file__).resolve().parents[2] / "docs/fixtures/general-research-source.md"


class CycleTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.case = Scenario(Path(tmp.name))
        self.data = self.case.root / "data"
        self.options = dict(config=self.case.config, project_id="test", command=FAKE, kind="thought")
        self.task([FIXTURE, self.case.root / "short.md"])

    def task(self, attachments, **options):
        case = self.case
        case.task = create_task(self.data, "夜間開館を試行する条件は？", attachments=attachments, **options)
        case.directory = self.data / "tasks" / case.task
        case.cycle = case.directory / "cycles/1"

    def submit(self):
        case = self.case
        response = submit_task(self.data, case.task, purpose="single_cycle", **self.options)
        case.root_id = response["slice_id"]
        return case.root_id

    def spec(self, sid):
        return read(self.case.cycle / "slices" / sid / "spec.json")

    def edit_decision(self, sid, edit):
        case = self.case
        record = case.submission(sid)
        file = case.root / "artifacts" / record["gleaner_task_id"] / "result.json"
        artifact = read(file)
        decision = json.loads(artifact["fields"]["decision_json"])
        edit(decision, record["submission"]["payload"]["sources"])
        artifact["fields"]["decision_json"] = json.dumps(decision)
        put(file, artifact)

    def first_round(self, children=1, indices=(1, 2)):
        case = self.case
        sid = self.submit()
        case.complete(sid, "spawn", [("thought", f"背景{i}", 1) for i in range(children)])

        def inputs(decision, refs):
            for child in decision["children"]:
                child["inputs"] = [refs[i] for i in indices]

        self.edit_decision(sid, inputs)
        case.advance()

    def start_leaf(self):
        case = self.case
        self.first_round()
        pre = case.node("背景0")["slice_id"]
        self.assertEqual(case.state["single_cycle"]["preliminary_node_id"], pre)
        self.assertEqual(cycle_phase(case.state), "preliminary")
        case.complete(pre, "spawn", [("research", "試行の条件は？", 1)])
        case.advance()
        return case.node("試行の条件は？")["slice_id"]

    def planning(self):
        case = self.case
        leaf = self.start_leaf()
        case.complete(leaf, summary="中央館で4週間試行。利用者数は未測定。")
        case.advance()
        pre = case.node("背景0")["slice_id"]
        self.assertEqual(self.spec(pre)["allowed_actions"], ["answer", "stop"])
        case.complete(pre, "answer")
        self.edit_decision(pre, lambda d, _: d.update(answer="中央館で4週間試行。利用者数は未測定。"))
        case.advance()
        return case.state["nodes"][case.root_id]["slice_id"]

    def test_preliminary_result_and_planning_inputs(self):  # 4A-03
        case = self.case
        sid = self.planning()
        pre = case.node("背景0")
        result = (case.directory / pre["result_path"]).read_text()
        for part in ("中央館", "4週間", "利用者数は未測定", case.node("試行の条件は？")["result_path"]):
            self.assertIn(part, result)
        self.assertEqual(cycle_phase(case.state), "planning")
        spec = self.spec(sid)
        self.assertEqual(spec["allowed_actions"], ["spawn", "stop"])
        self.assertEqual([i["path"] for i in spec["inputs"]], [
            f"cycles/1/slices/{sid}/brief.md", "attachments/1/general-research-source.md",
            "attachments/2/short.md", f"cycles/1/slices/{case.root_id}/decision.md", pre["result_path"]])

    def test_plan_registers_branches_once(self):  # 4A-04
        case = self.case
        sid = self.planning()
        case.complete(sid, "spawn", [("thought", "職員配置", 1), ("thought", "費用", 2)])
        reasoning = "先に配置を確認し、次に費用の測定可能性で判定する。"
        self.edit_decision(sid, lambda d, _: d.update(reasoning=reasoning))
        case.advance()
        self.assertEqual(json.loads(case.advance().stdout)["registered_slices"], [])
        state = case.state
        self.assertEqual(state["applied_decisions"].count(sid), 1)
        directory = case.cycle / "slices" / sid
        self.assertIn(reasoning, (directory / "decision.md").read_text())
        children = read(directory / "next.json")["children"]
        self.assertEqual([child["question"] for child in children], ["職員配置", "費用"])
        for child in children:
            node = case.node(child["question"])
            for field in ("inputs", "expected_output", "completion_criteria"):
                self.assertEqual(node[field], child[field])
            spec = self.spec(child["slice_id"])
            self.assertEqual(spec["child_inputs"], child["inputs"])
            self.assertEqual(spec["completion"], [child["expected_output"], child["completion_criteria"],
                                                  "回答に結論、反証とその影響、根拠、未確認点を入れる。"])
            self.assertEqual(sum(s["node_id"] == node["node_id"] for s in state["slices"]), 1)
        self.assertEqual(cycle_phase(state), "research")

    def test_invalid_first_spawn_stalls(self):  # 4A-05(a,b)
        case = self.case
        for count, indices in [(2, (1, 2)), (1, (2,)), (1, (2, 1))]:
            with self.subTest(count=count, indices=indices):
                self.task([FIXTURE, case.source])
                self.first_round(count, indices)
                state = case.state
                for record in [state["tree"], state["nodes"][case.root_id]]:
                    self.assertEqual((record["status"], record["reason"]), ("stalled", "cycle_phase_invalid"))
                self.assertEqual(len(state["slices"]), 1)
                self.assertEqual(state["nodes"][case.root_id]["children"], [])
                self.assertIsNone(state["single_cycle"]["preliminary_node_id"])
                self.assertEqual(state["applied_decisions"], [])

    def test_failed_leaf_resumes_preliminary_then_root(self):  # 4A-05(c)
        case = self.case
        leaf = self.start_leaf()
        case.status(leaf, "failed")
        case.advance()
        retry = case.node("試行の条件は？")["slice_id"]
        self.assertEqual(self.spec(retry), {**self.spec(leaf), "slice_id": retry})
        case.status(retry, "failed")
        case.advance()
        pre = case.node("背景0")["slice_id"]
        path = self.spec(pre)["inputs"][-1]["path"]
        self.assertEqual(path, case.node("試行の条件は？")["result_path"])
        self.assertIn("fixture reason", (case.directory / path).read_text())
        case.complete(pre, "stop")
        case.advance()
        sid = case.state["nodes"][case.root_id]["slice_id"]
        self.assertEqual(self.spec(sid)["inputs"][-1]["path"], case.node("背景0")["result_path"])
        case.complete(sid, "stop")
        self.assertEqual(json.loads(case.advance().stdout)["status"], "stopped")

    def test_summary_requires_reachable_evidence(self):
        case = self.case
        for source, status in [(0, "stalled"), (-1, "answered")]:
            with self.subTest(source=source):
                self.task([FIXTURE, case.source])
                sid = self.planning()
                case.complete(sid, "spawn", [("thought", "確認対象", -1)])
                case.advance()
                branch = case.node("確認対象")["slice_id"]
                case.complete(branch, "answer")
                case.advance()
                self.assertEqual(cycle_phase(case.state), "synthesis")
                summary = case.state["nodes"][case.root_id]["slice_id"]
                decision_path = f"cycles/1/slices/{sid}/decision.md"
                self.assertTrue(evidence_reachable(case.directory, case.state, [decision_path]))
                case.complete(summary, "answer", source=source)
                self.assertEqual(json.loads(case.advance().stdout)["status"], status)
                if status == "stalled":
                    self.assertEqual(case.state["tree"]["reason"], "cycle_evidence_unreachable")

    def test_reservation_recovery_and_exclusion(self):
        case = self.case
        with patch("deepalpha.workflow.submit.prepare_submission", side_effect=InterruptedError):
            with self.assertRaises(InterruptedError):
                self.submit()
        self.assertEqual(case.state["single_cycle"], dict(version=1, status="active",
                                                         preliminary_node_id=None, report=None))
        self.assertEqual(cycle_phase(case.state), "preliminary")
        with self.assertRaises(SubmissionError):
            submit_task(self.data, case.task, **self.options)
        sid = self.submit()
        self.assertEqual(self.submit(), sid)
        self.assertEqual(len(read(case.root / "queue.json")), 1)
        self.task([FIXTURE])
        submit_task(self.data, case.task, **self.options)
        with self.assertRaises(SubmissionError):
            self.submit()
        self.assertNotIn("single_cycle", case.state)

    def test_reservation_limits(self):
        for count, repeat, allowed in [(0, "once", False), (1, "once", True), (38, "once", True),
                                       (39, "once", False), (1, "continuous", False)]:
            with self.subTest(count=count, repeat=repeat):
                self.task([FIXTURE] * count, repeat=repeat)
                if allowed:
                    self.submit()
                else:
                    with self.assertRaises(SubmissionError):
                        self.submit()
                    self.assertEqual(self.case.state, {"cycle": 1, "slices": []})


class AcquisitionStartTests(TestCase):
    """Reservation, freezing and verification of the source catalog (6A-11)."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.case = Scenario(Path(tmp.name))
        self.data = self.case.root / "data"
        self.options = dict(config=self.case.config, project_id="test", command=FAKE, kind="thought",
                            purpose="single_cycle")

    def task(self, attachments=()):
        case = self.case
        case.task = create_task(self.data, "夜間開館は？", attachments=list(attachments))
        case.directory = self.data / "tasks" / case.task
        case.cycle = case.directory / "cycles/1"
        return case

    def start(self, catalog=None):
        return submit_task(self.data, self.case.task, catalog=catalog, **self.options)

    def refused(self, error, catalog=None):
        before = snapshot(self.case.root)
        with self.assertRaises(error):
            self.start(catalog)
        self.assertEqual(snapshot(self.case.root), before)

    def test_start_without_attachments_freezes_the_bytes_once(self):
        case = self.task()
        data = catalog_bytes()
        response = self.start(data)
        self.assertEqual((case.directory / "sources/catalog.json").read_bytes(), data)
        cycle = case.state["single_cycle"]
        self.assertEqual(set(cycle), {"version", "status", "preliminary_node_id", "report", "acquisition"})
        acquisition = cycle["acquisition"]
        self.assertEqual((cycle["version"], cycle["status"]), (2, "active"))
        self.assertEqual(acquisition["catalog_path"], "sources/catalog.json")
        self.assertEqual(acquisition["catalog_sha256"], hashlib.sha256(data).hexdigest())
        self.assertRegex(acquisition["started_at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        spec = read(case.cycle / "slices" / response["slice_id"] / "spec.json")
        self.assertEqual(spec["spec_version"], 2)
        self.assertEqual(len(spec["inputs"]), 1)

    def test_same_catalog_and_omitted_catalog_resume(self):
        case = self.task([self.case.root / "short.md"])
        first = self.start(catalog_bytes())
        before = snapshot(case.root)
        for catalog in (catalog_bytes(), None):
            again = self.start(catalog)
            self.assertEqual((again["slice_id"], again["duplicate"]), (first["slice_id"], True))
        self.assertEqual({k: v for k, v in snapshot(case.root).items() if not k.endswith("calls.jsonl")},
                         {k: v for k, v in before.items() if not k.endswith("calls.jsonl")})

    def test_refusals_change_nothing(self):
        # A different catalog on resume, then a version 1 cycle, then fresh refusals.
        self.task([self.case.root / "short.md"])
        self.start(catalog_bytes())
        self.refused(SubmissionError, catalog_bytes(user_agent="Other/2"))
        self.task([self.case.root / "short.md"])
        self.start()
        self.refused(SubmissionError, catalog_bytes())
        self.task()
        self.refused(SubmissionError)  # 0 attachments without a catalog
        self.task([self.case.root / "short.md"])
        for bad in (b"{", catalog_bytes(catalog_version=2), b"\xff"):
            self.refused(CatalogError, bad)
        self.task([self.case.root / "short.md"] * 39)
        self.refused(SubmissionError, catalog_bytes())
        self.assertFalse((self.case.directory / "sources").exists())

    def test_version_1_cycle_is_unchanged(self):
        self.task([self.case.root / "short.md"])
        response = self.start()
        self.assertEqual(self.case.state["single_cycle"],
                         {"version": 1, "status": "active", "preliminary_node_id": None, "report": None})
        self.assertEqual(read(self.case.cycle / "slices" / response["slice_id"] / "spec.json")["spec_version"], 1)
        self.assertFalse((self.case.directory / "sources").exists())

    def test_changed_catalog_stops_every_reader(self):
        case = self.task([self.case.root / "short.md"])
        self.start(catalog_bytes())
        path = case.directory / "sources/catalog.json"
        original = path.read_bytes()
        for label, damage in (("edited", lambda: path.write_bytes(original + b" ")),
                              ("invalid", lambda: path.write_bytes(b"{")),
                              ("deleted", path.unlink)):
            damage()
            before = snapshot(case.root)
            with self.subTest(label):
                with self.assertRaisesRegex(InvalidTaskRecord, "catalog_changed"):
                    self.start()
                for command in ("advance", "collect", "tree"):
                    extra = () if command == "tree" else ("--gleaner-command", FAKE)
                    done = case.cli(command, case.task, *extra, check=False)
                    self.assertEqual(done.returncode, 1, command)
                    self.assertIn("catalog_changed", done.stderr)
                self.assertEqual(snapshot(case.root), before)
            path.write_bytes(original)

    def test_interrupted_reservation(self):
        case = self.task([self.case.root / "short.md"])
        saved = case.directory / "sources/catalog.json"
        saved.parent.mkdir()
        saved.write_bytes(catalog_bytes())  # the bytes were frozen, then the process stopped
        self.refused(SubmissionError)  # never a version 1 cycle
        self.refused(SubmissionError, catalog_bytes(user_agent="Other/2"))
        self.assertNotIn("single_cycle", case.state)
        self.start(catalog_bytes())
        self.assertEqual(case.state["single_cycle"]["version"], 2)
        self.assertEqual(saved.read_bytes(), catalog_bytes())
