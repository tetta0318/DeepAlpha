"""Continuous tasks through separate CLI processes: due times and waiting (7B-05), reviews and the second cycle (7B-06)."""

import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario
from support.auto import Responder, multi_script
from support.web_model import WebScenario, web_model

SRC = str(Path(__file__).resolve().parents[2] / "src")
WEB = Path(__file__).resolve().parents[2] / "docs/fixtures/web"
REQUEST = "星川市立図書館の夜間開館の試行結果は？"

T0 = "2026-05-01T09:00:00Z"
HOURS = 2


class ContinuousBase(TestCase):
    watch = True

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.case = case = Scenario(Path(tmp.name))
        self.file = case.root / "watch.md"
        self.file.write_text("版A\n", encoding="utf-8")
        case.env = {"LOCK_CYCLE": "auto", "TEST_NOW": T0}
        extra = ["--watch-file", str(self.file)] if self.watch else []
        case.task = case.cli("create", "夜間開館の配置は？", "--attach", str(case.source), "--repeat", "continuous",
                             "--review-hours", str(HOURS), *extra).stdout.strip()
        case.directory = case.root / "data/tasks" / case.task
        case.use_cycle(1)
        self.responder = Responder(case, multi_script([["夜勤の配置人数"]]), "", follow=True)

    def at(self, moment):
        self.case.env["TEST_NOW"] = moment

    def run_cli(self, *extra):
        args = ["run", self.case.task, "--gleaner-command", FAKE, "--poll-seconds", "0.01",
                "--gleaner-config", str(self.case.config), "--project-id", "test", *extra]
        return self.case.cli(*args, check=False)

    def drive(self, limit=80):
        """Alternate the fake Gleaner and ``run`` until a call does not ask for more steps."""
        for _ in range(limit):
            self.responder()
            done = self.run_cli("--max-steps", "3")
            if done.returncode != 2:
                return done
        self.fail("The run did not finish.")

    def review(self, *extra):
        return self.case.cli("review", self.case.task, *extra, check=False)

    def ops(self):
        return json.loads((self.case.directory / "ops.json").read_text())

    def keys(self):
        queue = self.case.root / "queue.json"
        return sorted(json.loads(queue.read_text())) if queue.exists() else []

    def cycles(self):
        return sorted(p.name for p in (self.case.directory / "cycles").iterdir())

    def first_report(self):
        done = self.drive()
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result["status"], result["cycle"], result["reason"], result["next_review_at"]),
                         ("waiting_review", 1, "review_scheduled", "2026-05-01T11:00:00Z"))
        return result


class DueTimeTests(ContinuousBase):
    def test_7b05_before_the_due_time_nothing_is_read_or_started(self):
        first = self.first_report()
        keys, ops = self.keys(), self.ops()
        self.file.write_text("版B\n", encoding="utf-8")
        os.utime(self.file, (1, 1))
        self.at("2026-05-01T10:59:59Z")
        done = self.run_cli()
        self.assertEqual(done.returncode, 0, done.stderr)
        again = json.loads(done.stdout)
        self.assertEqual((again["status"], again["steps"], again["report_sha256"], again["next_review_at"]),
                         ("waiting_review", 0, first["report_sha256"], "2026-05-01T11:00:00Z"))
        self.assertEqual((self.keys(), self.ops(), self.cycles()), (keys, ops, ["1"]))
        self.file.unlink()  # a missing file is not looked at before the due time
        self.assertEqual(self.run_cli().returncode, 0)
        self.assertEqual(self.ops(), ops)

    def test_7b05_at_the_due_time_an_mtime_only_change_moves_the_due_time_by_the_hours(self):
        self.first_report()
        keys = self.keys()
        os.utime(self.file, (1, 1))  # the bytes stay the same
        self.at("2026-05-01T11:00:00Z")
        done = self.run_cli()
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result["status"], result["reason"], result["steps"], result["next_review_at"]),
                         ("waiting_review", "no_change", 0, "2026-05-01T13:00:00Z"))
        self.assertEqual((self.keys(), self.cycles()), (keys, ["1"]))
        self.at("2026-05-01T13:00:00Z")  # several periods later still start no cycle
        self.assertEqual(json.loads(self.run_cli().stdout)["next_review_at"], "2026-05-01T15:00:00Z")
        self.at("2026-05-02T09:00:00Z")
        self.assertEqual(json.loads(self.run_cli().stdout)["next_review_at"], "2026-05-02T11:00:00Z")
        self.assertEqual((self.keys(), self.cycles()), (keys, ["1"]))

    def test_7b05_an_unreadable_watched_file_at_the_due_time_is_an_error_that_keeps_the_due_time(self):
        self.first_report()
        before = self.ops()
        self.file.unlink()
        self.at("2026-05-01T11:00:00Z")
        done = self.run_cli()
        self.assertEqual(done.returncode, 1)
        self.assertIn("reason=review_source_invalid", done.stderr)
        self.assertIn(self.case.task, done.stderr)
        self.assertEqual(self.ops(), before)


class ReviewPathTests(ContinuousBase):
    def second_cycle(self, due):
        done = self.drive()
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result["status"], result["cycle"]), ("waiting_review", 2))
        case = self.case
        state = json.loads((case.directory / "cycles/2/state.json").read_text())
        root = state["origin"]["root_slice_id"]
        self.assertEqual(state["tree"]["root_node_id"], root)
        self.assertEqual(len([k for k in self.keys() if k.endswith(f":2:{root}")]), 1)
        changes = case.directory / "cycles/2/changes.md"
        self.assertTrue(changes.is_file())
        self.assertEqual(state["outcome"]["changes"]["path"], "cycles/2/changes.md")
        self.assertEqual(state["single_cycle"]["changes"], state["outcome"]["changes"])
        self.assertIn("watch.md", changes.read_text())
        report = (case.directory / "cycles/2/report.md").read_text()
        self.assertIn("今周の不変コピーと由来", report)
        self.assertNotIn(str(case.root), report + changes.read_text())  # never an absolute path
        self.assertEqual(self.ops()["next_review_at"], due)  # the closing time of the fake clock plus the hours
        return result

    def test_7b06_review_before_the_due_time_then_run_publishes_the_second_report_once(self):
        self.first_report()
        self.file.write_text("版B\n", encoding="utf-8")
        self.at("2026-05-01T10:00:00Z")
        done = self.review()
        self.assertEqual(done.returncode, 0, done.stderr)
        sent = json.loads(done.stdout)
        self.assertEqual((sent["result"], sent["cycle"]), ("pending", 2))
        self.assertEqual(json.loads(self.review().stdout)["result"], "already_pending")
        self.assertEqual(self.ops()["next_review_at"], "2026-05-01T11:00:00Z")  # a review never moves the due time
        self.second_cycle("2026-05-01T12:00:00Z")
        self.assertEqual(json.loads(self.review().stdout)["result"], "unchanged")
        self.assertEqual(json.loads(self.run_cli().stdout)["cycle"], 2)  # not due again: no third cycle
        self.assertEqual(self.cycles(), ["1", "2"])

    def test_7b06_automatic_check_after_the_due_time_gives_the_same_transition(self):
        self.first_report()
        self.file.write_text("版B\n", encoding="utf-8")
        self.at("2026-05-01T11:00:00Z")
        self.second_cycle("2026-05-01T13:00:00Z")
        self.assertEqual(self.cycles(), ["1", "2"])
        self.assertEqual(json.loads(self.review().stdout)["result"], "unchanged")


class ManualOnlyTests(ContinuousBase):
    watch = False

    def test_7b06_manual_file_intake_without_a_watched_file_makes_the_same_transition(self):
        self.first_report()
        manual = self.case.root / "manual.md"
        manual.write_text("手動の資料\n", encoding="utf-8")
        bad = self.review("--file", str(self.case.root / "missing.md"))
        self.assertEqual(bad.returncode, 1)
        self.assertIn("reason=review_source_invalid", bad.stderr)
        self.assertEqual(json.loads(self.review("--file", str(manual)).stdout)["result"], "pending")
        done = self.drive()
        self.assertEqual((done.returncode, json.loads(done.stdout)["cycle"]), (0, 2))
        self.assertTrue((self.case.directory / "cycles/2/changes.md").is_file())
        self.assertIn("manual.md", (self.case.directory / "cycles/2/changes.md").read_text())
        self.assertEqual(json.loads(self.review("--file", str(manual)).stdout)["result"], "unchanged")


class ProbeCrashTests(TestCase):
    """7B-08 (e): a real process stop around the saved probe never loses or duplicates a probe or a cycle."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.web = root / "web"
        shutil.copytree(WEB, self.web)
        data = json.loads((self.web / "catalog.json").read_text())
        data["pdf_command"] = [sys.executable, str(Path(__file__).resolve().parents[1] / "support/fake_pdftotext.py"), "{input}"]
        (self.web / "catalog.json").write_text(json.dumps(data, ensure_ascii=False))
        (root / "case").mkdir()
        self.case = case = WebScenario(root / "case")
        case.env = {"DEEPALPHA_WEB_FIXTURE": str(self.web / "responses.json"), "LOCK_CYCLE": "auto",
                    "TEST_NOW": T0, "PYTHONPATH": f"{Path(__file__).resolve().parents[1] / 'support/nonet'}:{SRC}"}
        case.task = case.cli("create", REQUEST, "--repeat", "continuous", "--review-hours", str(HOURS)).stdout.strip()
        case.directory = case.root / "data/tasks" / case.task
        case.use_cycle(1)
        self.responder = Responder(case, web_model(case), "", follow=True)
        self.drive()
        page = self.web / "pages/night-trial.html"
        page.write_text(page.read_text() + "<p>更新</p>")
        case.env["TEST_NOW"] = "2026-05-01T11:00:00Z"
        self.queue_before = self.keys()

    def run_cli(self, stop_at=None, probe_stop=None):
        case = self.case
        case.env.pop("TEST_PROBE_STOP", None)
        if probe_stop:
            case.env["TEST_PROBE_STOP"] = probe_stop
        return case.cli("run", case.task, "--gleaner-command", FAKE, "--poll-seconds", "0.01", "--max-steps", "3",
                        "--gleaner-config", str(case.config), "--project-id", "test", "--sources",
                        str(self.web / "catalog.json"), check=False, stop_at=stop_at)

    def drive(self):
        for _ in range(80):
            self.responder()
            done = self.run_cli()
            if done.returncode != 2:
                self.assertEqual(done.returncode, 0, done.stderr)
                return json.loads(done.stdout)
        self.fail("The run did not finish.")

    def keys(self):
        return sorted(json.loads((self.case.root / "queue.json").read_text()))

    def probes(self):
        folder = self.case.directory / "review/probes"
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def finish(self):
        result = self.drive()
        cycles = sorted(p.name for p in (self.case.directory / "cycles").iterdir())
        self.assertEqual((result["status"], result["cycle"], cycles), ("waiting_review", 2, ["1", "2"]))
        state = json.loads((self.case.directory / "cycles/2/state.json").read_text())
        root = state["origin"]["root_slice_id"]
        self.assertEqual(len([k for k in self.keys() if k.endswith(f":2:{root}")]), 1)
        return root

    def test_7b08_e_a_stop_before_the_probe_is_saved_starts_again_without_duplicates(self):
        self.assertEqual(self.run_cli(probe_stop="before_save").returncode, 93)
        self.assertEqual(self.probes(), [])
        ops = json.loads((self.case.directory / "ops.json").read_text())
        self.assertEqual((ops["status"], ops["transition"], self.keys()), ("waiting_review", None, self.queue_before))
        self.finish()
        self.assertEqual(self.probes(), ["1-1.json"])

    def test_7b08_e_a_stop_after_the_probe_is_saved_takes_the_saved_change_again(self):
        self.assertEqual(self.run_cli(probe_stop="after_save").returncode, 94)
        self.assertEqual(self.probes(), ["1-1.json"])
        self.assertIsNone(json.loads((self.case.directory / "ops.json").read_text())["transition"])
        self.finish()
        self.assertEqual(self.probes(), ["1-1.json"])  # the change was not probed away by a second record

    def test_7b08_e_a_stop_after_the_transition_keeps_its_root_and_probe(self):
        self.assertEqual(self.run_cli(stop_at="ops.transition_saved").returncode, 86)
        saved = json.loads((self.case.directory / "ops.json").read_text())["transition"]
        self.assertEqual(saved["probe"]["path"], "review/probes/1-1.json")
        self.assertEqual(self.finish(), saved["root_slice_id"])
        self.assertEqual(self.probes(), ["1-1.json"])

    def test_7b08_e_review_without_a_file_probes_and_the_next_run_starts_the_cycle(self):
        done = self.case.cli("review", self.case.task, check=False)
        self.assertEqual((done.returncode, json.loads(done.stdout)), (0, {"result": "pending", "cycle": 2, "sha256": None}))
        self.assertEqual(json.loads(self.case.cli("review", self.case.task).stdout)["result"], "already_pending")
        self.assertEqual(self.probes(), ["1-1.json"])
        self.finish()
