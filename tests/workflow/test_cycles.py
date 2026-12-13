"""One cycle for any cycle number (7A-02): cycle 2 next to an untouched cycle 1, in both instruction versions."""

import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from deepalpha.acquire import Fetcher
from deepalpha.research import parse_catalog
from deepalpha.workflow import (
    InvalidTaskRecord, SubmissionError, advance_tree, create_task, run_cycle_at, show_tree, submit_task,
)
from deepalpha.workflow.handoff import prepare_cycle_inputs

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario, catalog_bytes
from support.auto import Responder
from support.fake_web import FakeClock, FakeTransport, MemoryHosts, forbid_network, html

HOST = "https://stats.example.go.jp/"
PAGE = {"type": "page", "source": "gov-stats", "url": HOST + "table"}


def respond(state, node, material):
    """Scenario: preliminary reads a page (version 2) or a research leaf (version 1), a branch, then the answer."""
    v2 = state.get("single_cycle", {}).get("version") == 2
    if node["node_id"] == state["tree"]["root_node_id"]:
        if node["round"] == 1:
            return "spawn", [("thought", "前調査", tuple(range(1, 1 + len(node["inputs"]))))], "", None  # every root input
        return ("spawn", [("thought", "枝", 1)], "", None) if node["round"] == 2 else ("answer", (), "", "結論")
    if node["question"] == "前調査":
        if node["round"] == 1:
            return "spawn", [("acquire", "人口は？", None, PAGE) if v2 else ("research", "対象は？", 1)], "", None
        return "answer", (), "", "背景を確認した。"
    if node["kind"] == "thought":
        return "answer", (), "", "検討した。"
    return None, (), "中央館。", None


def tree_hashes(directory):
    return {str(p.relative_to(directory)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(directory.rglob("*")) if p.is_file() and p.name != ".submit.lock"}


class CycleBase(TestCase):
    version2 = False
    attach = 1
    script = staticmethod(respond)

    def setUp(self):
        guard = forbid_network()
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        case = self.case = Scenario(Path(tmp.name))
        case.v2 = self.version2
        self.data = case.root / "data"
        extra = []
        for i in range(self.attach - 1):  # small extra attachments, e.g. to fill the input budget
            extra.append(case.root / f"a{i:02d}.md")
            extra[-1].write_text(f"資料{i}")
        case.task = create_task(self.data, "夜間開館の条件は？", repeat="3", attachments=[case.source, *extra])  # later cycles need a counted task
        case.directory = self.data / "tasks" / case.task
        case.use_cycle(1)
        self.transport = FakeTransport()
        self.transport.script[HOST + "table"] = html("<p>人口は100人</p>")
        self.fetcher = Fetcher(parse_catalog(catalog_bytes()), self.transport, FakeClock(), MemoryHosts())
        environment = patch.dict(os.environ, {"LOCK_TASK": case.task, "STOP_AFTER": ""})
        environment.start()
        self.addCleanup(environment.stop)

    def options(self):
        extra = dict(catalog=catalog_bytes(), fetcher=self.fetcher) if self.version2 else {}
        return dict(config=self.case.config, project_id="test", command=FAKE, poll_seconds=0.5, **extra)

    def run_cycle_n(self, number, root_id=None):
        case = self.case
        case.use_cycle(number)
        responder = Responder(case, self.script, "")
        if number == 1:
            return run_cycle_at(self.data, case.task, 1, case.task, sleep=responder, **self.options()), responder
        prepare_cycle_inputs(self.data, case.task, number, root_id)  # the saved transition a later cycle requires
        os.environ["LOCK_CYCLE"] = str(number)
        self.addCleanup(os.environ.pop, "LOCK_CYCLE", None)
        return run_cycle_at(self.data, case.task, number, root_id, sleep=responder, **self.options()), responder

    def queue_keys(self):
        return list(json.loads((self.case.root / "queue.json").read_text()))


class CycleTwoTests(CycleBase):
    def check_cycle_two(self):
        case, task = self.case, self.case.task
        first, _ = self.run_cycle_n(1)
        self.assertEqual((first["status"], first["report"]), ("closed", "cycles/1/report.md"))
        keys_one = self.queue_keys()
        self.assertEqual(keys_one[0], f"deepalpha:{task}:1:{task}")  # pinned: cycle 1 root key and slice ID
        self.assertTrue(all(k.startswith(f"deepalpha:{task}:1:") for k in keys_one))
        root_one = json.loads((case.cycle / "submission.json").read_text())
        self.assertTrue(all(p.startswith(f"deepalpha/{task}/1/{task}/") for p in root_one["submission"]["payload"]["sources"]))
        before, context = tree_hashes(case.directory / "cycles/1"), (case.directory / "context.md").read_bytes()
        root_two = str(uuid4())
        second, _ = self.run_cycle_n(2, root_two)
        self.assertEqual((second["status"], second["report"]), ("closed", "cycles/2/report.md"))
        state = case.state
        self.assertEqual((state["cycle"], state["tree"]["root_node_id"]), (2, root_two))
        new_keys = [k for k in self.queue_keys() if k not in keys_one]
        self.assertEqual(len(new_keys), len(state["slices"]))
        self.assertEqual(new_keys[0], f"deepalpha:{task}:2:{root_two}")
        self.assertTrue(all(k.startswith(f"deepalpha:{task}:2:") for k in new_keys))
        for entry in state["slices"]:
            sid = entry["slice_id"]
            base = case.cycle if sid == root_two else case.cycle / "slices" / sid
            record = json.loads((base / "submission.json").read_text())
            self.assertEqual(record["idempotency_key"], f"deepalpha:{task}:2:{sid}")
            self.assertTrue(all(p.startswith(f"deepalpha/{task}/2/{record.get('source_slice_id', sid)}/")
                                for p in record["submission"]["payload"]["sources"]))
            spec = json.loads((case.cycle / "slices" / sid / "spec.json").read_text())
            self.assertEqual(spec["cycle"], 2)
            self.assertTrue(all(i["path"].startswith(("attachments/", "cycles/2/")) for i in spec["inputs"]))
        report = (case.cycle / "report.md").read_text()
        self.assertEqual(second["report_sha256"], hashlib.sha256(report.encode()).hexdigest())
        self.assertRegex(report, r"\]\(slices/[0-9a-f-]{36}/decision\.md\)")
        self.assertNotIn("cycles/1", report)
        self.assertEqual(tree_hashes(case.directory / "cycles/1"), before)
        self.assertIn(b"cycles/2/report.md", (case.directory / "context.md").read_bytes())
        self.assertNotEqual((case.directory / "context.md").read_bytes(), context)
        return second, root_two

    def test_7a02_version_1_cycle_two(self):  # 7A-02
        self.check_cycle_two()
        self.assertEqual(self.run_cycle_n(2, self.case.root_id)[0]["steps"], 0)  # a closed cycle is only verified

class CycleTwoV2Tests(CycleTwoTests):
    version2 = True

    def test_7a02_version_2_cycle_two(self):  # 7A-02
        second, _ = self.check_cycle_two()
        self.assertEqual((second["retrieved"], second["unobtainable"]), (1, 0))
        shared = json.loads((self.case.directory / "sources/catalog.json").read_text())
        self.assertEqual(shared, json.loads(catalog_bytes()))
        self.assertEqual(len(list((self.case.directory / "cycles/2/fetches").iterdir())), 1)  # fetched again, not reused
        self.assertEqual([u for u in self.transport.urls() if u == HOST + "table"], [HOST + "table"] * 2)
        self.assertEqual(self.case.state["single_cycle"]["acquisition"]["catalog_sha256"],
                         json.loads((self.case.directory / "cycles/1/state.json").read_text())
                         ["single_cycle"]["acquisition"]["catalog_sha256"])

    def test_7a02_collection_of_another_cycle_is_not_applied(self):  # 7A-02
        case = self.case
        self.run_cycle_n(1)
        root_two = str(uuid4())
        prepare_cycle_inputs(self.data, case.task, 2, root_two)
        responder = Responder(case, respond, "", frozen=True)
        case.use_cycle(2)
        os.environ["LOCK_CYCLE"] = "2"
        self.addCleanup(os.environ.pop, "LOCK_CYCLE", None)
        result = run_cycle_at(self.data, case.task, 2, root_two, max_steps=1, sleep=responder, **self.options())
        self.assertEqual(result["status"], "step_limit")
        foreign = json.loads((case.directory / "cycles/1/collection.json").read_text())
        (case.cycle / "collection.json").write_text(json.dumps({**foreign, "slice_id": root_two}) + "\n")
        with self.assertRaises(InvalidTaskRecord):
            advance_tree(self.data, case.task, command=FAKE, cycle=2)

    def test_7a02_root_slice_id_rules(self):  # 7A-02
        case = self.case
        self.run_cycle_n(1)
        prepare_cycle_inputs(self.data, case.task, 2, str(uuid4()))
        kwargs = dict(config=case.config, project_id="test", command=FAKE, kind="thought", purpose="single_cycle")
        for bad in (None, "not-a-uuid", case.task.upper(), case.task.replace("-", "")):
            with self.subTest(root=bad), self.assertRaises(SubmissionError):
                submit_task(self.data, case.task, cycle=2, root_slice_id=bad, **kwargs)
        with self.assertRaises(ValueError):
            show_tree(self.data, case.task, 0)
