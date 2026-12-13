"""Counted tasks across cycles (7A-06, 7A-07, 7A-09): outcomes, transitions and the shared step budget."""

import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from datetime import datetime, timezone
from unittest.mock import patch

from deepalpha.workflow import (
    RunError, SubmissionError, create_task, request_review, run_continuous, run_counted, run_cycle_at, submit_task,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario
from support.auto import Responder, multi_script
from support.fake_web import forbid_network

OPEN = ["夜勤の配置人数"]


class MultiBase(TestCase):
    repeat = "3"

    def setUp(self):
        guard = forbid_network()
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        case = self.case = Scenario(Path(tmp.name))
        self.data = case.root / "data"
        case.task = create_task(self.data, "夜間開館の配置は？", effort="detailed", format="ranking",
                                repeat=self.repeat, attachments=[case.source])
        case.directory = self.data / "tasks" / case.task
        case.use_cycle(1)
        self.responders = {}
        env = patch.dict(os.environ, {"LOCK_TASK": case.task, "LOCK_CYCLE": "auto", "STOP_AFTER": ""})
        env.start()
        self.addCleanup(env.stop)

    def run_it(self, script, **options):
        case = self.case
        responder = self.responders.setdefault(id(script), Responder(case, script, "", follow=True))  # keeps its stages
        return run_counted(self.data, case.task, config=case.config, project_id="test", command=FAKE,
                           poll_seconds=0.5, sleep=responder, **options), responder

    def state(self, number):
        return json.loads((self.case.directory / f"cycles/{number}/state.json").read_text())

    def ops(self):
        return json.loads((self.case.directory / "ops.json").read_text())

    def keys(self):
        return list(json.loads((self.case.root / "queue.json").read_text()))

    def cycles(self):
        return sorted(p.name for p in (self.case.directory / "cycles").iterdir())


class OutcomeTests(MultiBase):
    def test_7a06_questions_then_sufficient_keeps_conditions(self):
        result, _ = self.run_it(multi_script([OPEN, []]))
        case = self.case
        self.assertEqual((result["status"], result["reason"], result["cycle"]), ("closed", "sufficient", 2))
        self.assertEqual(self.cycles(), ["1", "2"])  # the third cycle is never registered
        self.assertFalse([k for k in self.keys() if f":{case.task}:3:" in k])
        self.assertEqual([self.state(n)["outcome"]["reason"] for n in (1, 2)], ["questions_remain", "sufficient"])
        self.assertEqual((self.ops()["status"], self.ops()["reason"], self.ops()["last_closed_cycle"]),
                         ("closed", "sufficient", 2))
        for number in (1, 2):
            state = self.state(number)
            outcome = state["outcome"]
            root = state["nodes"][state["tree"]["root_node_id"]]
            self.assertEqual(outcome["slice_id"], root["slice_id"])
            decision = case.directory / outcome["decision"]["path"]
            self.assertEqual(hashlib.sha256(decision.read_bytes()).hexdigest(), outcome["decision"]["sha256"])
            spec = json.loads((case.directory / f"cycles/{number}/slices/{root['slice_id']}/spec.json").read_text())
            text = "\n".join(spec["completion"])
            self.assertIn("重要な数値・比較条件の年度", text)  # detailed
            self.assertIn("比較軸と対象範囲", text)  # ranking
            self.assertIn("open_questions には、結論・順位・採否を左右し", text)
            self.assertEqual(len(spec["completion"]), 7)
            self.assertTrue((case.directory / f"cycles/{number}/report.md").is_file())
        self.assertEqual(self.state(2)["origin"]["root_slice_id"], self.state(2)["tree"]["root_node_id"])
        self.assertEqual(self.state(2)["outcome"]["handed_from"]["report"]["sha256"],
                         self.state(1)["outcome"]["report"]["sha256"])
        self.assertEqual(result["report_sha256"], self.state(2)["outcome"]["report"]["sha256"])

    def test_7a06_sufficient_in_the_first_cycle_ends_there(self):
        result, _ = self.run_it(multi_script([[]]))
        self.assertEqual((result["status"], result["reason"], result["cycle"]), ("closed", "sufficient", 1))
        self.assertEqual(self.cycles(), ["1"])
        self.assertTrue(all(f":{self.case.task}:1:" in k for k in self.keys()))
        self.assertEqual(self.run_it(multi_script([[]]))[0]["steps"], 0)  # a finished task is only reported

    def test_7a07_three_cycles_end_at_the_limit(self):
        result, _ = self.run_it(multi_script([OPEN]))
        self.assertEqual((result["status"], result["reason"], result["cycle"]), ("closed", "cycle_limit", 3))
        self.assertEqual(self.cycles(), ["1", "2", "3"])  # no cycles/4
        self.assertEqual([self.state(n)["outcome"]["reason"] for n in (1, 2, 3)],
                         ["questions_remain", "questions_remain", "cycle_limit"])
        reports = [(self.case.directory / f"cycles/{n}/report.md").read_text() for n in (1, 2, 3)]
        self.assertIn("夜勤の配置人数", reports[2])  # the final report names the remaining question
        self.assertEqual(len(set(reports)), 3)
        self.assertEqual(len({self.state(n)["tree"]["root_node_id"] for n in (1, 2, 3)}), 3)

    def test_7a07_root_stop_is_limited_in_one_report(self):
        result, _ = self.run_it(multi_script(stop=True))
        self.assertEqual((result["status"], result["reason"], result["kind"], result["cycle"]),
                         ("closed", "limited", "limited", 1))
        self.assertEqual(self.cycles(), ["1"])

    def test_7a07_tree_failure_is_an_error_without_a_new_report(self):
        with self.assertRaises(RunError):
            self.run_it(multi_script(fail=True))
        self.assertFalse((self.case.directory / "cycles/1/report.md").exists())
        self.assertEqual(self.ops()["status"], "failed")
        self.assertNotIn("outcome", self.state(1))


class BudgetAndGuardTests(MultiBase):
    def test_7a09_one_budget_and_no_redo_of_cycle_one(self):
        script = multi_script([OPEN, []])
        steps, seen = 0, None
        for _ in range(80):
            result, responder = self.run_it(script, max_steps=1)
            steps += result["steps"]
            self.assertLessEqual(result["steps"], 1)
            if result["status"] == "closed":
                break
            if result["reason"] == "questions_remain" and seen is None:  # the last unit of the budget closed cycle 1
                seen = result
                self.assertEqual(self.ops()["status"], "next_cycle")
                self.assertEqual(self.cycles(), ["1"])
                before = list(self.keys())
            responder()
        self.assertIsNotNone(seen)
        self.assertEqual((result["status"], result["reason"], result["cycle"]), ("closed", "sufficient", 2))
        self.assertEqual([k for k in self.keys() if k in before], before)
        self.assertEqual(len([k for k in self.keys() if f":{self.case.task}:1:" in k]), len(before))  # cycle 1 not redone

    def test_7a09_a_later_cycle_needs_a_counted_task_and_a_saved_transition(self):
        case = self.case
        once = create_task(self.data, "単発", attachments=[case.source])
        root = "11111111-1111-4111-8111-111111111111"
        for task in (once, case.task):  # unprepared cycle 2: refused before anything is written
            with self.subTest(task=task):
                with self.assertRaises(SubmissionError):
                    run_cycle_at(self.data, task, 2, root, config=case.config, project_id="test", command=FAKE)
                with self.assertRaises(SubmissionError):
                    submit_task(self.data, task, config=case.config, project_id="test", command=FAKE, cycle=2,
                                root_slice_id=root, kind="thought", purpose="single_cycle")
                self.assertFalse((self.data / "tasks" / task / "cycles/2").exists())

    def stop_between_cycles(self, script):
        for _ in range(80):
            result, responder = self.run_it(script, max_steps=1)
            if self.ops()["status"] == "next_cycle":
                return
            responder()
        self.fail("cycle 1 did not close")

    def refused_before_cycle_two(self, script, **options):
        keys, ops = self.keys(), self.ops()
        with self.assertRaises(SubmissionError) as caught:
            self.run_it(script, **options)
        self.assertEqual((self.keys(), self.ops(), self.cycles()), (keys, ops, ["1"]))
        return caught.exception

    def test_7a09_a_config_changed_between_cycles_is_refused(self):
        script = multi_script([OPEN, []])
        self.stop_between_cycles(script)
        original = self.case.config.read_bytes()
        self.case.config.write_bytes(original + b"\n")
        self.assertEqual(self.refused_before_cycle_two(script).code, "submission_target_conflict")
        self.case.config.write_bytes(original)
        self.assertEqual(self.run_it(script)[0]["reason"], "sufficient")

    def test_7a09_a_version_1_task_never_takes_a_catalog_in_a_later_cycle(self):
        script = multi_script([OPEN, []])
        self.stop_between_cycles(script)
        catalog = Path(__file__).resolve().parents[2] / "docs/fixtures/web/catalog.json"
        self.refused_before_cycle_two(script, catalog=catalog.read_bytes())
        self.assertFalse((self.case.directory / "sources").exists())

    def test_7a05_a_finished_task_verifies_its_report_again(self):
        self.run_it(multi_script([[]]))
        with (self.case.directory / "cycles/1/report.md").open("ab") as report:
            report.write(b" ")
        with self.assertRaises(ValueError):
            self.run_it(multi_script([[]]))


class ContinuousWaitTests(MultiBase):
    """7B-07: a new version during an active cycle only becomes pending; the saved IDs are collected again."""

    repeat = "continuous"

    def test_7b07_late_version_waits_for_the_first_report_and_opens_cycle_two_once(self):
        case = self.case
        new = case.root / "new.md"
        new.write_text("新版\n", encoding="utf-8")
        clock = lambda: datetime(2026, 5, 1, 9, 0, 0, tzinfo=timezone.utc)
        frozen = Responder(case, multi_script([OPEN]), "", frozen=True, follow=True)

        def run_it(sleep, steps):
            return run_continuous(self.data, case.task, config=case.config, project_id="test", command=FAKE,
                                  poll_seconds=0.5, sleep=sleep, max_steps=steps, clock=clock)

        self.assertEqual(run_it(frozen, 1)["status"], "step_limit")
        gleaner_id = json.loads((case.cycle / "submission.json").read_text())["gleaner_task_id"]
        for state, revision in (("queued", 0), ("blocked", 0), ("active", 1)):
            case.status(case.task, state, revision)
            result = run_it(frozen, 1)
            self.assertEqual((result["status"], result["waiting"][0]["gleaner_state"]), ("step_limit", state))
            if state == "blocked":  # a new version arrives while the cycle waits
                self.assertEqual(request_review(self.data, case.task, new, clock=clock)["result"], "pending")
        keys = self.keys()
        self.assertEqual((self.ops()["status"], self.ops()["current_cycle"]), ("active", 1))
        self.assertEqual(self.ops()["pending_source"]["sha256"], hashlib.sha256("新版\n".encode()).hexdigest())
        self.assertEqual(self.cycles(), ["1"])

        responder = Responder(case, multi_script([OPEN]), "", follow=True)
        result = run_it(responder, 120)  # restart: the same external ID is collected, the cycle closes once
        self.assertEqual((result["status"], result["cycle"], result["reason"]), ("waiting_review", 1, "review_scheduled"))
        self.assertEqual(json.loads((case.cycle / "submission.json").read_text())["gleaner_task_id"], gleaner_id)
        self.assertEqual(self.cycles(), ["1"])  # the pending version did not start a cycle by itself
        self.assertTrue(set(keys) <= set(self.keys()))
        before = len(self.state(1)["slices"])
        late = run_it(responder, 1)  # opens cycle 2 from the pending version, before the due time
        self.assertEqual((late["status"], late["cycle"]), ("step_limit", 2))
        self.assertEqual(len(self.state(1)["slices"]), before)
        self.assertEqual(self.cycles(), ["1", "2"])
        self.assertEqual(self.state(2)["origin"]["material"]["sha256"], hashlib.sha256(new.read_bytes()).hexdigest())
        self.assertEqual(self.state(2)["origin"]["material"]["name"], "new.md")
        self.assertEqual(len([k for k in self.keys() if f":{case.task}:2:" in k and self.state(2)["origin"]["root_slice_id"] in k]), 1)
        self.assertEqual(self.ops()["pending_source"], None)
