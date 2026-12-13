"""Notifications through real processes (7C-07): a stop between the record and its notification, for the three events."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE
from support.auto import Responder, multi_script
from support.fleet import Fleet

STOPPED = 86


class EventsCli(Fleet):
    def setUp(self):
        super().setUp()
        self.case.env = {"LOCK_TASK": "*", "LOCK_CYCLE": "auto", "TEST_NOW": "2026-05-01T09:00:00Z"}

    def run_cli(self, task, stop_at=None):
        return self.cli("run", task, "--gleaner-command", FAKE, "--poll-seconds", "0.01", "--max-steps", "3",
                        "--gleaner-config", str(self.case.config), "--project-id", "test", stop_at=stop_at)

    def drive(self, task, script, stop_at=None, limit=60):
        """Alternate the fake Gleaner and ``run`` until a call does not ask for more steps."""
        self.at(task)
        responder = Responder(self.case, script, "", follow=True)
        for _ in range(limit):
            responder()
            done = self.run_cli(task, stop_at)
            if done.returncode != 2:
                return done
        self.fail("The run did not finish.")

    def events(self, task):
        done = self.cli("events", task)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)

    def files(self, task):
        directory = self.directory(task) / "events"
        return sorted(p.name for p in directory.iterdir()) if directory.exists() else []

    def test_7c07_report_stopped_before_its_notification_is_notified_once_by_events(self):
        for point in ("event.written", "report.closed"):
            with self.subTest(point=point):
                task = self.create(repeat="continuous")
                self.assertEqual(self.drive(task, multi_script([[]]), stop_at=point).returncode, STOPPED)
                if point == "event.written":
                    self.assertEqual(self.files(task), [])  # the outcome is saved, the notification is not
                    self.assertEqual(self.read(task, "ops.json")["status"], "waiting_review")
                shown = self.events(task)
                self.assertEqual([(e["cycle"], e["type"]) for e in shown], [(1, "report")])
                self.assertEqual(shown[0]["report"], self.read(task, "cycles/1/state.json")["outcome"]["report"])
                self.assertEqual(shown[0]["at"], self.read(task, "cycles/1/state.json")["outcome"]["closed_at"])
                saved = (self.directory(task) / "events/1-report.json").read_bytes()
                self.assertEqual(self.events(task), shown)  # a second query adds nothing
                self.assertEqual(self.drive(task, multi_script([[]])).returncode, 0)  # waiting: not due, nothing new
                self.assertEqual(self.files(task), ["1-report.json"])
                self.assertEqual((self.directory(task) / "events/1-report.json").read_bytes(), saved)

    def test_7c07_report_is_notified_by_the_next_run_when_no_query_came_first(self):
        task = self.create(repeat="2")
        self.assertEqual(self.drive(task, multi_script([["未確認"]]), stop_at="event.written").returncode, STOPPED)
        self.assertEqual(self.files(task), [])
        self.run_cli(task)  # resumes: the missing notification is written before anything else
        self.assertEqual(self.files(task)[0], "1-report.json")
        self.assertEqual(json.loads((self.directory(task) / "events/1-report.json").read_text())["reason"], "questions_remain")

    def test_7c07_terminal_failure_keeps_one_notification_and_its_first_time(self):
        task = self.create(repeat="2")
        self.assertEqual(self.drive(task, multi_script(fail=True), stop_at="event.written").returncode, STOPPED)
        failed = self.read(task, "ops.json")["failed"]
        self.assertEqual(self.files(task), [])
        shown = self.events(task)
        self.assertEqual([(e["cycle"], e["type"], e["at"], e["reason"]) for e in shown],
                         [(1, "failed", failed["at"], failed["reason"])])
        saved = (self.directory(task) / "events/1-failed.json").read_bytes()
        for _ in range(2):  # run the failed task again: the same cycle gives no second notification
            self.case.env["TEST_NOW"] = "2026-06-01T09:00:00Z"
            self.assertEqual(self.drive(task, multi_script(fail=True), limit=3).returncode, 1)
        self.assertEqual(self.read(task, "ops.json")["failed"], failed)
        self.assertEqual(self.files(task), ["1-failed.json"])
        self.assertEqual((self.directory(task) / "events/1-failed.json").read_bytes(), saved)

    def test_7c07_user_stop_between_stop_json_and_its_notification(self):
        for point in ("stop.recorded", "event.written"):
            with self.subTest(point=point):
                task = self.create()
                self.assertEqual(self.cli(*self.dispatch_args()).returncode, 0)
                self.assertEqual(self.cli("stop", task, stop_at=point).returncode, STOPPED)
                self.assertEqual(self.files(task), [])
                shown = self.events(task)
                stop = self.read(task, "stop.json")
                self.assertEqual([(e["cycle"], e["type"], e["reason"], e["at"]) for e in shown],
                                 [(1, "stopped", "user_stopped", stop["stopped_at"])])
                self.assertEqual(self.cli("stop", task).returncode, 0)
                self.assertEqual(self.cli("dispatch", *self.dispatch_args()[1:]).returncode, 0)
                self.assertEqual(self.files(task), ["1-stopped.json"])

    def test_7c07_stop_that_meets_an_unreflected_report_notifies_both(self):
        task = self.create(repeat="continuous")
        self.assertEqual(self.drive(task, multi_script([[]]), stop_at="report.closed").returncode, STOPPED)
        self.assertEqual(self.read(task, "ops.json")["status"], "active")  # the run had not moved the task yet
        stopped = self.cli("stop", task)
        self.assertEqual((stopped.returncode, json.loads(stopped.stdout)["cycle"]), (0, 1), stopped.stderr)
        self.assertEqual([(e["cycle"], e["type"]) for e in self.events(task)], [(1, "report"), (1, "stopped")])
        self.assertEqual(self.files(task), ["1-report.json", "1-stopped.json"])
        self.assertEqual(self.events(task)[1]["report"]["path"], "cycles/1/report.md")

    def test_7c07_a_one_time_task_shows_its_report_from_saved_records_without_writing(self):
        task = self.create()
        self.assertEqual(self.drive(task, multi_script([[]])).returncode, 0)
        shown = self.events(task)
        self.assertEqual([(e["cycle"], e["type"], e["at"]) for e in shown], [(1, "report", None)])
        self.assertEqual(shown[0]["report"]["path"], "cycles/1/report.md")
        self.assertEqual(self.files(task), [])
        self.assertFalse((self.directory(task) / "ops.json").exists())
