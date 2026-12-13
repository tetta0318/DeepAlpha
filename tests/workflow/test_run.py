"""Run single cycles end to end through run_cycle with an injected sleep and a stateful fake."""

import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deepalpha.workflow import (
    AdvanceError, GleanerError, RunError, create_task, run_cycle, submit_task, SubmissionError, InvalidTaskRecord,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario, put
from support.auto import Responder, reference_script, script

REFUSED = (ValueError, GleanerError)
ORIGINAL = "対象は中央館。夜間開館の職員配置は2名とする。"
CHANGED = "対象は中央館。夜間開館の職員配置は未定。"


class RunBase(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.case = Scenario(Path(tmp.name))
        self.data = self.case.root / "data"

    def make(self, text=ORIGINAL, **options):
        case = self.case
        case.source.write_text(text)
        case.task = create_task(self.data, "夜間開館の負担は？", attachments=[case.source], **options)
        case.directory = self.data / "tasks" / case.task
        case.cycle = case.directory / "cycles/1"
        return Responder(case, script, text)

    def run_task(self, sleep, **options):
        settings = dict(config=self.case.config, project_id="test", command=FAKE, poll_seconds=0.5)
        with patch.dict(os.environ, {"LOCK_TASK": self.case.task, "STOP_AFTER": ""}):
            return run_cycle(self.data, self.case.task, sleep=sleep, **{**settings, **options})

    def tree(self):
        return {str(p.relative_to(self.case.root)): p.read_bytes()
                for p in sorted(self.case.root.rglob("*")) if p.is_file() and p.name != ".submit.lock"}


class RunTests(RunBase):
    def test_materials_decide_report(self):  # 4B-06
        reports = []
        for text in (ORIGINAL, CHANGED):
            responder = self.make(text)
            result = self.run_task(responder)
            self.assertEqual(result["status"], "closed")
            self.assertEqual(result["report"], "cycles/1/report.md")
            body = (self.case.cycle / "report.md").read_text()
            self.assertEqual(result["report_sha256"], hashlib.sha256(body.encode()).hexdigest())
            self.assertIn(f"attachments/1/{self.case.source.name}", body)
            reports.append((body, [n["question"] for n in self.case.state["nodes"].values()]))
        self.assertIn("結論: 2名配置", reports[0][0])
        self.assertIn("2名配置の負担は？", reports[0][1])
        self.assertIn("結論: 人数未定", reports[1][0])
        self.assertIn("必要人数の確認は？", reports[1][1])
        self.assertNotIn("必要人数の確認は？", reports[0][1])

    def test_unattended_run(self):  # 4B-07
        responder = self.make()
        result = self.run_task(responder)
        self.assertEqual((result["status"], result["kind"]), ("closed", "answered"))
        self.assertTrue(responder.sleeps and set(responder.sleeps) == {0.5})
        state = self.case.state
        self.assertEqual(state["single_cycle"]["status"], "closed")
        self.assertEqual(len(responder.enqueued()), len(state["slices"]))
        self.assertEqual(len({s["slice_id"] for s in state["slices"]}), len(state["slices"]))
        self.assertEqual(self.run_task(responder)["steps"], 0)  # a closed cycle is only verified

    def test_step_limit_and_resume(self):  # 4B-08
        responder = self.make()
        responder.frozen = True
        result = self.run_task(responder, max_steps=2)
        none_scheduler = {
            "now": None, "reasons": None, "categories": None, "control": {"paused": None, "stopped": None},
            "decision": {"action": None, "reasons": None, "next_check_at": None},
            "next_check_at": None, "outstanding_settlement": None,
        }
        waiting = {"slice_id": self.case.task, "node_id": self.case.task, "kind": "thought",
                   "status": "waiting", "gleaner_state": "queued", "checkpoint_revision": 0,
                   "reason": None, "block": None, "retry_at": None, "attempt": None}
        self.assertEqual(result, {"task_id": self.case.task, "status": "step_limit",
                                  "phase": "preliminary", "tree_status": "running", "steps": 2,
                                  "waiting": [waiting], "gleaner": none_scheduler,
                                  "attention": [], "errors": []})
        self.assertEqual(len(responder.sleeps), 1)
        keys = set(responder.enqueued())
        responder.frozen = False
        result = self.run_task(responder, config=None, project_id=None)
        self.assertEqual(result["status"], "closed")
        self.assertTrue(keys <= set(responder.enqueued()))
        self.assertEqual(self.case.state["tree"]["root_node_id"], self.case.task)
        self.assertEqual(len(self.case.state["single_cycle"]["report"]["sha256"]), 64)

    def test_last_allowed_call_still_closes(self):
        needed = self.run_task(self.make())["steps"]
        responder = self.make()
        result = self.run_task(responder, max_steps=needed - 1)
        self.assertEqual(result["status"], "step_limit")
        self.assertNotIn("single_cycle_report", result)
        responder = self.make()
        self.assertEqual(self.run_task(responder, max_steps=needed)["status"], "closed")

    def test_refusals_change_nothing(self):  # 4B-09
        case = self.case
        responder = self.make()
        refusals = [
            dict(max_steps=0), dict(poll_seconds=0), dict(poll_seconds=math.inf),
            dict(poll_seconds=math.nan), dict(config=None), dict(project_id=None),
        ]
        for options in refusals:
            before = self.tree()
            with self.assertRaises(REFUSED, msg=str(options)):
                self.run_task(responder, **options)
            self.assertEqual(self.tree(), before)
            self.assertNotIn("single_cycle", case.state)
        self.assertEqual(responder.enqueued(), {})

    def test_task_shapes_refused(self):  # 4B-09
        for count, repeat in ((0, "once"), (39, "once"), (1, "2")):
            files = []
            for index in range(count):
                path = self.case.root / f"a{index}.md"
                path.write_text(f"資料{index}")
                files.append(path)
            task = create_task(self.data, "問い？", attachments=files, repeat=repeat)
            self.case.task = task
            before = self.tree()
            with self.assertRaises(REFUSED):
                self.run_task(lambda s: None)
            self.assertEqual(self.tree(), before)
            self.assertEqual(self.tree().get("queue.json"), None)

    def test_foreign_roots_and_mismatch(self):  # 4B-09
        responder = self.make()
        submit_task(self.data, self.case.task, config=self.case.config, project_id="test",
                    command=FAKE, kind="thought")
        before = self.tree()
        with self.assertRaises(InvalidTaskRecord):
            self.run_task(responder)
        self.assertEqual(self.tree(), before)

        self.make()
        submit_task(self.data, self.case.task, config=self.case.config, project_id="test",
                    command=FAKE, kind="research")
        before = self.tree()
        with self.assertRaises(REFUSED):
            self.run_task(responder)
        self.assertEqual(self.tree(), before)

        responder = self.make()
        responder.frozen = True
        self.run_task(responder, max_steps=1)
        other = self.case.root / "other.json"
        other.write_text(self.case.config.read_text())
        before = self.tree()
        for options in (dict(project_id="elsewhere"), dict(config=other)):
            with self.assertRaises(SubmissionError):
                self.run_task(responder, **options)
            self.assertEqual(self.tree(), before)

    def test_failed_tree_is_not_closed(self):
        responder = self.make()
        responder.frozen = True
        self.run_task(responder, max_steps=1)
        self.case.status(self.case.task, "cancelled")
        with self.assertRaisesRegex(RunError, "failed"):
            self.run_task(responder)
        self.assertFalse((self.case.cycle / "report.md").exists())
        self.assertEqual(self.case.state["single_cycle"]["status"], "active")


class RecoveryRunTests(RunBase):
    def faults(self, *items):
        put(self.case.root / "faults.json", list(items))

    def reference(self):
        responder = self.make()
        responder.respond = reference_script()
        return responder

    def test_transient_status_errors_are_waited_out(self):  # 5A-07(a)
        responder = self.reference()
        self.faults({"command": "status", "kind": "fail", "times": 2})
        result = self.run_task(responder)
        self.assertEqual(result["status"], "closed")
        self.assertTrue(responder.sleeps)
        self.assertEqual(len(responder.enqueued()), len(self.case.state["slices"]))
        calls = [json.loads(line) for line in (self.case.root / "calls.jsonl").read_text().splitlines()]
        self.assertEqual(sum(1 for c in calls if c["result"] == "failed"), 2)

    def test_persistent_status_errors_reach_the_step_limit(self):  # 5A-07(b)
        responder = self.reference()
        self.faults({"command": "status", "kind": "fail"})
        result = self.run_task(responder, max_steps=3)
        self.assertEqual((result["status"], result["steps"]), ("step_limit", 3))
        self.assertEqual(result["errors"][0]["code"], "command_failed")
        self.assertEqual(result["errors"][0]["stage"], "collect")
        self.assertTrue(result["errors"][0]["transient"])

    def test_missing_artifact_is_a_wait(self):  # 5A-08
        responder = self.make()
        responder.frozen = True
        self.run_task(responder, max_steps=1)
        (self.case.root / "artifacts").mkdir(exist_ok=True)
        self.case.status(self.case.task, "succeeded")
        result = self.run_task(responder, max_steps=1)
        self.assertEqual(result["status"], "step_limit")
        self.assertEqual([e["code"] for e in result["errors"]], ["result_unavailable"])
        self.assertEqual(result["waiting"][0]["gleaner_state"], "queued")

    def test_permanent_error_is_not_swallowed(self):  # 5A-08
        responder = self.make()
        responder.frozen = True
        self.run_task(responder, max_steps=1)
        self.case.status(self.case.task, "succeeded")  # no artifact root exists
        with self.assertRaises(AdvanceError) as caught:
            self.run_task(responder, max_steps=3)
        self.assertEqual((caught.exception.code, caught.exception.transient), ("config_invalid", False))

    def test_waiting_reasons_for_queued_and_blocked(self):  # 5A-09
        responder = self.make()
        responder.frozen = True
        root = self.case.task
        put(self.case.root / "status" / root, {
            "state": "queued", "checkpoint_revision": 0, "reason": None,
            "block": {"reason": "no_free_slot"}, "retry_at": "2030-01-01T00:00:00Z"})
        result = self.run_task(responder, max_steps=2)
        self.assertEqual(result["status"], "step_limit")
        item, = result["waiting"]
        self.assertEqual((item["slice_id"], item["gleaner_state"], item["block"], item["retry_at"]),
                         (root, "queued", {"reason": "no_free_slot"}, "2030-01-01T00:00:00Z"))
        self.assertEqual(result["attention"], [])
        queued = responder.enqueued()
        put(self.case.root / "status" / root, {
            "state": "blocked", "checkpoint_revision": 0, "reason": "needs operator", "block": None})
        result = self.run_task(responder, max_steps=2)
        item, = result["waiting"]
        self.assertEqual((item["gleaner_state"], item["reason"]), ("blocked", "needs operator"))
        self.assertEqual([a["category"] for a in result["attention"]], ["blocked_slice"])
        self.assertEqual(responder.enqueued(), queued)
        (self.case.root / "status" / root).unlink()
        responder.frozen = False
        self.assertEqual(self.run_task(responder, config=None, project_id=None)["status"], "closed")
