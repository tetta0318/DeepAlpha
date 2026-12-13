"""One dispatch opportunity (7C-03, 7C-04): prepare without enqueue, one registration, reservation, errors."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE
from support.fleet import Fleet


class DispatchTests(Fleet):
    def test_7c03_a_root_is_prepared_and_registered_in_one_opportunity(self):
        result = self.dispatch()
        self.assertEqual(result["status"], "progress")
        self.assertEqual([o["task_id"] for o in result["opportunities"]], [self.first])
        self.assertEqual(len(self.keys()), 1)
        self.assertEqual(self.dispatch_record()["reservation"], None)

    def test_7c03_ten_children_prepared_but_one_enqueue(self):
        case = self.at(self.first)
        self.dispatch()
        case.complete(self.first, "spawn", [("thought", "背景0", (1, 2))])
        self.dispatch()
        pre = case.node("背景0")["slice_id"]
        case.complete(pre, "spawn", [("research", f"質問{i}", 1) for i in range(10)])
        before = len(self.keys())
        result = self.dispatch()
        prepared = [s for s in case.state["slices"] if s["status"] == "prepared"]
        self.assertEqual(len(result["opportunities"]), 1)
        self.assertEqual(len(self.keys()), before + 1)
        self.assertEqual(len(prepared), 9)
        self.assertEqual({r["priority"] for r in self.queue().values()}, {10})

    def test_7c03_waiting_high_task_does_not_use_the_opportunity(self):
        high, low = self.create("high"), self.create("low")
        self.assertEqual([o["task_id"] for o in self.dispatch()["opportunities"]], [high])
        # the high root is queued: collecting it asks Gleaner only and takes nothing from the next opportunity
        got = [self.dispatch()["opportunities"][0]["task_id"] for _ in range(2)]
        self.assertEqual(sorted(got), sorted([self.first, low]))
        self.assertEqual(len(self.keys()), 3)
        self.assertEqual([len(self.keys(t)) for t in (high, self.first, low)], [1, 1, 1])
        self.assertEqual(self.dispatch()["status"], "idle")
        self.assertEqual(len(self.keys()), 3)

    def test_7c03_idle_leaves_the_cursor_and_reports_zero_opportunities(self):
        self.dispatch()
        before = self.dispatch_record()
        result = self.dispatch(turns=3)
        self.assertEqual((result["status"], result["opportunities"]), ("idle", []))
        self.assertEqual(self.dispatch_record(), before)

    def test_7c04_temporary_error_and_damaged_task_do_not_stop_healthy_ones(self):
        flaky = self.create("high")
        damaged = self.create()
        (self.directory(damaged) / "task.json").write_text("{")
        self.faults({"command": "enqueue", "kind": "fail_before_store", "slice": flaky, "times": 1})
        result = self.dispatch()
        self.assertEqual([o["task_id"] for o in result["opportunities"]], [self.first])
        errors = {e["task_id"]: e for e in result["errors"]}
        self.assertEqual((errors[flaky]["reason"], errors[flaky]["transient"]), ("command_failed", True))
        self.assertEqual((errors[damaged]["reason"], errors[damaged]["transient"]), ("invalid_task_record", False))
        self.assertIsNone(self.dispatch_record()["reservation"])
        key = self.read(flaky, "cycles/1/submission.json")["idempotency_key"]
        again = self.dispatch()  # the same key is replayed, not a new one
        self.assertEqual([o["key"] for o in again["opportunities"]], [key])
        self.assertEqual(self.keys(flaky), [key])

    def test_7c03_stopped_other_project_and_other_kinds_are_listed_with_reasons(self):
        from deepalpha.workflow import stop_task, submit_task
        stopped, foreign, old, general, bare = (self.create() for _ in range(5))
        stop_task(self.data, stopped)
        submit_task(self.data, general, config=self.case.config, project_id="test", command=FAKE, kind="research")
        submit_task(self.data, foreign, config=self.case.config, project_id="elsewhere", command=FAKE, kind="thought",
                    purpose="single_cycle")
        record = self.read(old, "task.json")  # a 1A record has only these three keys
        (self.directory(old) / "task.json").write_text(json.dumps({k: record[k] for k in ("task_id", "request", "status")}))
        (self.directory(bare) / "task.json").write_text(json.dumps({**self.read(bare, "task.json"), "attachments": []}))
        result = self.dispatch()
        reasons = {e["task_id"]: e["reason"] for e in result["excluded"]}
        self.assertEqual(reasons, {stopped: "stopped", general: "root_purpose_conflict", foreign: "other_project",
                                   old: "unsupported_task_format"})
        self.assertEqual({e["task_id"]: e["reason"] for e in result["errors"]}, {bare: "source_material_required"})
        self.assertEqual([o["task_id"] for o in result["opportunities"]], [self.first])

    def test_7c04_a_task_damaged_after_its_reservation_does_not_block_the_others(self):
        from unittest.mock import patch
        from deepalpha.workflow import dispatch as entry
        module = sys.modules[entry.__module__]
        high = self.create("high")

        class Cut(Exception):
            pass

        def cut(point):
            if point == "dispatch.reserved":
                raise Cut

        with patch.object(module, "failpoint", cut), self.assertRaises(Cut):
            self.dispatch()
        self.assertEqual(self.dispatch_record()["reservation"]["task_id"], high)
        (self.directory(high) / "cycles/1/submission.json").write_text("{")
        result = self.dispatch()
        self.assertEqual([o["task_id"] for o in result["opportunities"]], [self.first])
        self.assertEqual([(e["task_id"], e["reason"]) for e in result["errors"]], [(high, "invalid_task_record")])
        self.assertIsNone(self.dispatch_record()["reservation"])
