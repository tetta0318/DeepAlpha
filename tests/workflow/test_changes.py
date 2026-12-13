"""Publishing cycles/<n>/changes.md with the report of a continuous task's closing cycle (7B-01, 7B-02)."""

import hashlib
import json
import sys
from pathlib import Path
from unittest.mock import patch

from deepalpha.workflow import SubmissionError, close_cycle, show_task

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support.auto import multi_script
from test_multi_cycle import MultiBase, OPEN


class Crash(Exception):
    pass


def crash_at(name):
    def failpoint(point):
        if point == name:
            raise Crash(point)
    return failpoint


class ChangesFlowTests(MultiBase):
    repeat = "2"

    def setUp(self):
        super().setUp()
        self.run_it(multi_script([OPEN, []]))  # two closed cycles of a counted task
        d = self.case.directory
        self.report1 = (d / "cycles/1/report.md").read_bytes()
        self.report2 = (d / "cycles/2/report.md").read_bytes()
        self.assertFalse((d / "cycles/2/changes.md").exists())  # a counted task has none
        self.assertEqual(self.state(2)["single_cycle"].get("changes"), None)
        self.reopen(2, "continuous")

    def reopen(self, number, mode):
        """Turn the closed cycle back into an unclosed one of a task with schedule ``mode``."""
        d = self.case.directory
        schedule = json.loads((d / "schedule.json").read_text())
        (d / "schedule.json").write_text(json.dumps({**schedule, "mode": mode}))
        path = d / f"cycles/{number}/state.json"
        state = json.loads(path.read_text())
        state["single_cycle"]["status"] = "active"
        for key in ("outcome", "changes"):
            state.pop(key, None)
        state["single_cycle"].pop("changes", None)
        path.write_text(json.dumps(state))
        (d / f"cycles/{number}/report.md").unlink(missing_ok=True)
        (d / f"cycles/{number}/changes.md").unlink(missing_ok=True)

    def close(self, point=None):
        if point is None:
            return close_cycle(self.data, self.case.task, 2)
        def lost(*args):
            raise Crash("state not saved")

        target = "deepalpha.workflow.report.save_state" if point == "before.closed" else "deepalpha.workflow.report.failpoint"
        with patch(target, lost if point == "before.closed" else crash_at(point)):
            with self.assertRaises(Crash):
                close_cycle(self.data, self.case.task, 2)

    def files(self):
        d = self.case.directory / "cycles/2"
        return {n: (d / n).read_bytes() if (d / n).exists() else None for n in ("report.md", "changes.md")}

    def test_7b01_continuous_second_cycle_writes_changes_with_both_reports(self):
        report = self.close()
        d = self.case.directory
        text = (d / "cycles/2/changes.md").read_text()
        record = self.state(2)["single_cycle"]["changes"]
        self.assertEqual(record, {"path": "cycles/2/changes.md", "sha256": hashlib.sha256(text.encode()).hexdigest()})
        self.assertIn(hashlib.sha256(self.report1).hexdigest(), text)
        self.assertIn(report["sha256"], text)
        self.assertIn("夜勤の配置人数", text)  # the question of the first cycle is listed as resolved
        self.assertEqual(show_task(self.data, self.case.task)["latest_changes"], "cycles/2/changes.md")

    def test_7b01_first_cycle_and_counted_second_cycle_have_no_changes(self):
        d = self.case.directory
        self.assertFalse((d / "cycles/1/changes.md").exists())
        self.reopen(2, "count")
        self.close()
        self.assertFalse((d / "cycles/2/changes.md").exists())
        self.assertNotIn("changes", self.state(2)["single_cycle"])

    def test_7b01_a_crash_between_any_two_writes_resumes_to_the_same_bytes(self):
        self.close()
        want = self.files()
        for point in ("report.written", "before.closed", "report.closed"):
            self.reopen(2, "continuous")
            self.close(point)
            self.close()
            self.assertEqual(self.files(), want, point)
            self.assertEqual(self.state(2)["single_cycle"]["status"], "closed")

    def test_7b02_rerun_keeps_the_bytes_and_a_changed_file_is_a_conflict(self):
        self.close()
        want = self.files()
        self.assertEqual(self.close()["sha256"], hashlib.sha256(want["report.md"]).hexdigest())
        self.assertEqual(self.files(), want)
        path = self.case.directory / "cycles/2/changes.md"
        path.write_bytes(want["changes.md"] + b"x")
        with self.assertRaises(SubmissionError) as caught:
            self.close()
        self.assertEqual(caught.exception.code, "change_report_conflict")
        path.unlink()
        with self.assertRaises(SubmissionError) as caught:
            self.close()
        self.assertEqual(caught.exception.code, "change_report_conflict")
