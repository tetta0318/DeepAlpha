"""Drive the run command through separate CLI processes with a stateful fake Gleaner."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario, put
from support.auto import Responder, script


class RunCliTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.case = Scenario(Path(tmp.name))
        self.case.source.write_text("対象は中央館。")
        self.case.task = self.case.cli("create", "夜間開館は？", "--attach", str(self.case.source)).stdout.strip()
        self.case.directory = self.case.root / "data/tasks" / self.case.task
        self.case.cycle = self.case.directory / "cycles/1"
        self.responder = Responder(self.case, script, "対象は中央館。")

    def run_cli(self, *extra, first=False):
        args = ["run", self.case.task, "--gleaner-command", FAKE, "--poll-seconds", "0.01", *extra]
        if first:
            args += ["--gleaner-config", str(self.case.config), "--project-id", "test"]
        return self.case.cli(*args, check=False)

    def test_first_run_and_resume(self):  # 4B-07, 4B-08
        done = self.run_cli("--max-steps", "2", first=True)
        self.assertEqual(done.returncode, 2, done.stderr)
        report = json.loads(done.stdout)
        self.assertEqual((report["status"], report["steps"]), ("step_limit", 2))
        self.assertIn(report["phase"], {"preliminary", "planning", "research", "synthesis"})
        for _ in range(60):
            self.responder()
            done = self.run_cli("--max-steps", "2")
            if done.returncode != 2:
                break
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result["status"], result["kind"]), ("closed", "answered"))
        self.assertTrue((self.case.cycle / "report.md").is_file())
        again = self.run_cli()
        self.assertEqual((again.returncode, json.loads(again.stdout)["report"]), (0, result["report"]))

    def test_errors_exit_one(self):  # 4B-09
        for extra, first in ((("--max-steps", "0"), True), (("--poll-seconds", "0"), True),
                             (("--poll-seconds", "inf"), True), ((), False)):
            done = self.run_cli(*extra, first=first)
            self.assertEqual(done.returncode, 1, (extra, done.stderr))
            self.assertTrue(done.stderr.startswith("Error:"))
            self.assertEqual(done.stdout, "")
        self.assertNotIn("single_cycle", json.loads((self.case.cycle / "state.json").read_text()))

    def test_failed_tree_exits_one(self):
        self.run_cli("--max-steps", "1", first=True)
        self.case.status(self.case.task, "cancelled")
        done = self.run_cli()
        self.assertEqual(done.returncode, 1)
        self.assertIn("failed", done.stderr)
        self.assertFalse((self.case.cycle / "report.md").exists())

    def test_attention_lines(self):  # 5A-14
        root = self.case.task
        attempt = {"ordinal": 1, "attempt_id": "att-1", "phase": "settling",
                   "settlement_state": "unsettled", "recovery_reason": "ambiguous_zero_delta"}
        put(self.case.root / "status" / root, {
            "state": "active", "checkpoint_revision": 0, "reason": None, "block": None,
            "retry_at": None, "cancel_requested": False, "attempts": [{"ordinal": 0}, attempt]})
        put(self.case.root / "scheduler.json", {
            "now": "N", "reasons": ["settlement_pending"], "categories": ["unresolved_attempt"],
            "outstanding_settlement": [
                {"attempt_id": "att-1", "phase": "settling", "settlement_state": "unsettled",
                 "recovery_reason": "ambiguous_zero_delta"},
                {"attempt_id": "other", "phase": "settling", "settlement_state": "unsettled",
                 "recovery_reason": "ambiguous_zero_delta"}]})
        done = self.run_cli("--max-steps", "2", first=True)
        self.assertEqual(done.returncode, 2, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual([(a["category"], a.get("attempt_id"), a.get("slice_id", "-")) for a in result["attention"]],
                         [("unresolved_attempt", None, "-"), ("unresolved_attempt", "att-1", root),
                          ("unresolved_attempt", "other", None), ("blocked_slice", None, root)])
        self.assertEqual(result["attention"][1]["recovery_reason"], "ambiguous_zero_delta")
        self.assertEqual(result["gleaner"]["categories"], ["unresolved_attempt"])
        self.assertEqual(len(result["gleaner"]["outstanding_settlement"]), 2)
        self.assertEqual(result["waiting"][0]["attempt"]["attempt_id"], "att-1")
        lines = [line for line in done.stderr.splitlines() if line.startswith("Attention:")]
        self.assertEqual(len(lines), 4)
        self.assertIn("(attempt att-1, slice " + root + ")", lines[1])
        self.assertTrue((self.case.cycle / "gleaner_status.json").is_file())
        context = (self.case.directory / "context.md").read_text()
        self.assertNotIn("ambiguous_zero_delta", context)

    def test_old_shaped_status_is_not_an_error(self):  # 5A-14
        done = self.run_cli("--max-steps", "2", first=True)
        self.assertEqual(done.returncode, 2, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result["attention"], result["errors"]), ([], []))
        self.assertIsNone(result["gleaner"]["categories"])
        self.assertIsNone(result["waiting"][0]["attempt"])
        self.assertNotIn("Attention:", done.stderr)
