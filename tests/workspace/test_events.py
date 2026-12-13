"""Check the notification store (7C-07 storage side): write-once files, ordering, damaged records, ops.json extras."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from deepalpha.workspace import InvalidTaskRecord, load_events, load_ops, new_ops, save_ops, write_event


def event(cycle, kind, at="2026-05-01T09:00:00Z", **extra):
    return {"task_id": "t", "cycle": cycle, "type": kind, "reason": "r", "at": at, "report": None, "changes": None,
            **extra}


class EventStoreTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name)

    def test_7c07_a_repeat_converges_on_the_same_bytes(self):
        record = event(2, "report", report={"path": "cycles/2/report.md", "sha256": "ab", "kind": "answered"})
        first = write_event(self.directory, record)
        path = self.directory / "events/2-report.json"
        before = path.read_bytes()
        self.assertEqual(write_event(self.directory, dict(reversed(list(record.items())))), first)
        self.assertEqual(path.read_bytes(), before)
        self.assertEqual(load_events(self.directory), [record])

    def test_7c07_a_different_record_for_the_same_occurrence_is_refused(self):
        write_event(self.directory, event(1, "failed"))
        with self.assertRaises(InvalidTaskRecord):
            write_event(self.directory, event(1, "failed", reason="other"))
        self.assertEqual(len(list((self.directory / "events").iterdir())), 1)

    def test_7c07_racing_writers_leave_one_file(self):
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(lambda _: write_event(self.directory, event(1, "stopped")), range(16)))
        self.assertEqual([p.name for p in (self.directory / "events").iterdir()], ["1-stopped.json"])

    def test_7c07_events_are_listed_by_cycle_then_time_within_a_cycle(self):
        for record in (event(2, "stopped", "2026-05-03T00:00:00Z"), event(1, "stopped", "2026-05-02T00:00:00Z"),
                       event(1, "report", "2026-05-01T00:00:00Z"), event(2, "report", "2026-05-02T00:00:00Z")):
            write_event(self.directory, record)
        self.assertEqual([(e["cycle"], e["type"]) for e in load_events(self.directory)],
                         [(1, "report"), (1, "stopped"), (2, "report"), (2, "stopped")])

    def test_7c07_no_events_directory_is_an_empty_list(self):
        self.assertEqual(load_events(self.directory), [])

    def test_7c07_malformed_records_and_mismatched_names_are_rejected(self):
        for bad in (event(0, "report"), event(1, "other"), {**event(1, "report"), "extra": 1}, {"cycle": 1}):
            with self.assertRaises(InvalidTaskRecord):
                write_event(self.directory, bad)
        write_event(self.directory, event(1, "report"))
        (self.directory / "events/1-report.json").rename(self.directory / "events/2-report.json")
        with self.assertRaises(InvalidTaskRecord):
            load_events(self.directory)
        (self.directory / "events/2-report.json").write_text("{")
        with self.assertRaises(InvalidTaskRecord):
            load_events(self.directory)

    def test_7c07_ops_accepts_the_optional_failed_key_and_still_rejects_others(self):
        ops = new_ops()
        save_ops(self.directory, ops)
        self.assertNotIn("failed", load_ops(self.directory))
        ops["failed"] = {"cycle": 1, "reason": "x", "at": "2026-05-01T09:00:00Z"}
        save_ops(self.directory, ops)
        self.assertEqual(load_ops(self.directory)["failed"]["cycle"], 1)
        (self.directory / "ops.json").write_text(json.dumps({**ops, "unknown": 1}))
        with self.assertRaises(InvalidTaskRecord):
            load_ops(self.directory)
