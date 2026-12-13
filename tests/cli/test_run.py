"""Drive the run command through separate CLI processes with a stateful fake Gleaner."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario, catalog_bytes, put, snapshot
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


class RunSourcesTests(TestCase):
    """run --sources: start, resume and refusals (6A-11)."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.case = Scenario(Path(tmp.name))
        self.catalog = self.case.root / "sources.json"
        self.catalog.write_bytes(catalog_bytes())

    def task(self, *attachments):
        case = self.case
        args = [arg for item in attachments for arg in ("--attach", str(item))]
        case.task = case.cli("create", "夜間開館は？", *args).stdout.strip()
        case.directory = case.root / "data/tasks" / case.task
        case.cycle = case.directory / "cycles/1"
        return case

    def run_cli(self, *extra, first=True, sources=True):
        args = ["run", self.case.task, "--gleaner-command", FAKE, "--poll-seconds", "0.01", "--max-steps", "1"]
        if first:
            args += ["--gleaner-config", str(self.case.config), "--project-id", "test"]
        if sources:
            args += ["--sources", str(self.catalog)]
        return self.case.cli(*args, *extra, check=False)

    def refused(self, *, first=True, sources=True, text="Error:"):
        before = snapshot(self.case.root)
        done = self.run_cli(first=first, sources=sources)
        self.assertEqual((done.returncode, done.stdout), (1, ""), done.stderr)
        self.assertIn(text, done.stderr)
        self.assertEqual(snapshot(self.case.root), before)

    def test_start_with_zero_attachments_and_resume(self):
        case = self.task()
        done = self.run_cli()
        self.assertEqual(done.returncode, 2, done.stderr)
        frozen = case.directory / "sources/catalog.json"
        self.assertEqual(frozen.read_bytes(), self.catalog.read_bytes())
        cycle = case.state["single_cycle"]
        self.assertEqual((cycle["version"], cycle["acquisition"]["catalog_path"]), (2, "sources/catalog.json"))
        sid = case.task
        self.assertEqual(json.loads((case.cycle / "slices" / sid / "spec.json").read_text())["spec_version"], 2)
        self.assertIn("## 情報源", (case.cycle / "slices" / sid / "brief.md").read_text())
        for first, sources in ((False, True), (False, False)):  # same catalog, then --sources omitted
            again = self.run_cli(first=first, sources=sources)
            self.assertEqual(again.returncode, 2, again.stderr)
            self.assertEqual(case.state["single_cycle"], cycle)
            self.assertEqual(frozen.read_bytes(), self.catalog.read_bytes())

    def test_refusals_change_nothing(self):
        self.task(self.case.source)
        self.assertEqual(self.run_cli().returncode, 2)
        self.catalog.write_bytes(catalog_bytes(user_agent="Other/2"))
        self.refused(first=False)  # a different catalog on resume
        self.task(self.case.source)
        self.assertEqual(self.run_cli(sources=False).returncode, 2)  # a version 1 cycle
        self.refused(first=False)  # --sources on a version 1 cycle
        self.task()
        self.refused(sources=False)  # no attachments without --sources
        self.task(self.case.source)
        for bad in (b"{", catalog_bytes(catalog_version=2)):
            self.catalog.write_bytes(bad)
            self.refused()
        self.task(*[self.case.source] * 39)
        self.catalog.write_bytes(catalog_bytes())
        self.refused()
        self.assertFalse((self.case.directory / "sources").exists())

    def test_changed_catalog_blocks_run_and_advance(self):
        case = self.task(self.case.source)
        self.assertEqual(self.run_cli().returncode, 2)
        frozen = case.directory / "sources/catalog.json"
        frozen.write_bytes(frozen.read_bytes() + b" ")
        before = snapshot(case.root)
        for done in (self.run_cli(first=False, sources=False), self.run_cli(first=False),
                     case.advance(check=False)):
            self.assertEqual((done.returncode, done.stdout), (1, ""))
            self.assertIn("catalog_changed", done.stderr)
        self.assertEqual(snapshot(case.root), before)  # no calls, registrations or state changes

    def test_interrupted_reservation(self):
        case = self.task(self.case.source)
        saved = case.directory / "sources/catalog.json"
        saved.parent.mkdir()
        saved.write_bytes(self.catalog.read_bytes())  # frozen, then stopped before single_cycle
        self.refused(sources=False)  # never starts a version 1 cycle
        self.assertNotIn("single_cycle", case.state)
        done = self.run_cli()  # the same bytes continue the reservation
        self.assertEqual(done.returncode, 2, done.stderr)
        self.assertEqual(case.state["single_cycle"]["version"], 2)
