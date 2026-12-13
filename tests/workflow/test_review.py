"""Review intake, clock, duplicates and the source bound to a cycle (7B-03, 7B-04)."""

from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from threading import Barrier, Thread
from unittest import TestCase
from unittest.mock import patch

from deepalpha.gleaner import SubmissionError
from deepalpha.workflow import (
    InvalidRequest, create_task, evidence_reachable, open_review_cycle, periodic_review, request_review, run_counted,
)
from deepalpha.workflow.cycle import check_input_budget, require_prepared, thought_root_spec
from deepalpha.workflow.handoff import verify_origin
from deepalpha.workflow.review import due_time, format_utc
from deepalpha.workspace import ReviewError, load_ops, load_task, new_ops, save_ops, task_directory

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario
from support.auto import Responder, multi_script
from support.fake_web import forbid_network

ROOT = "5d0f5b0e-0f0f-4f0f-8f0f-0f0f0f0f0f0f"
T0 = datetime(2026, 5, 1, 9, 0, 0, tzinfo=timezone.utc)


class ReviewBase(TestCase):
    watch = True
    hours = None
    attachments = 1

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.data = self.root / "data"
        self.file = self.root / "watch.md"
        self.file.write_text("版A\n", encoding="utf-8")
        self.attached = self.root / "att.md"
        self.attached.write_text("添付\n", encoding="utf-8")
        self.task = create_task(self.data, "継続調査", repeat="continuous", attachments=[self.attached] * self.attachments,
                                watch_file=self.file if self.watch else None, review_hours=self.hours)
        self.directory = task_directory(self.data, self.task)
        self.clock = lambda: T0

    def review(self, file=None, **kw):
        return request_review(self.data, self.task, file, clock=kw.get("clock", self.clock))

    def ops(self):
        return load_ops(self.directory)

    def sha(self, text):
        return hashlib.sha256(text.encode()).hexdigest()

    def stored(self):
        folder = self.directory / "review" / "sources"
        return sorted(p.name for p in folder.iterdir()) if folder.is_dir() else []

    def consume(self, text):
        """Stand in for a cycle that took the pending version ``text``."""
        ops = self.ops()
        ops.update(consumed_source={"path": f"review/sources/{self.sha(text)}.md", "sha256": self.sha(text),
                                    "bytes": len(text.encode())}, pending_source=None, status="active")
        save_ops(self.directory, ops)


class IntakeTests(ReviewBase):
    def test_7b03_same_bytes_twice_give_one_pending_with_the_same_sha(self):
        first, second = self.review(), self.review()
        self.assertEqual((first["result"], second["result"]), ("pending", "already_pending"))
        self.assertEqual(first["sha256"], second["sha256"])
        self.assertEqual(first["sha256"], self.sha("版A\n"))
        self.assertEqual((first["cycle"], len(self.stored())), (1, 1))
        pending = self.ops()["pending_source"]
        self.assertEqual((pending["origin"], pending["received_at"]), ({"kind": "watch", "name": "watch.md"},
                                                                         "2026-05-01T09:00:00Z"))

    def test_7b03_a_changed_file_while_pending_is_review_pending_and_keeps_the_first(self):
        self.review()
        self.file.write_text("版B\n", encoding="utf-8")
        with self.assertRaises(ReviewError) as caught:
            self.review()
        self.assertEqual(caught.exception.code, "review_pending")
        self.assertEqual(self.ops()["pending_source"]["sha256"], self.sha("版A\n"))
        self.assertEqual(self.stored(), [self.sha("版A\n") + ".md"])

    def test_7b03_after_consuming_b_the_original_a_is_a_new_change(self):
        self.review()
        self.consume("版A\n")
        self.assertEqual(self.review()["result"], "unchanged")  # same as consumed; a touch does not matter
        os.utime(self.file, (1, 1))
        self.assertEqual(self.review()["result"], "unchanged")
        self.file.write_text("版B\n", encoding="utf-8")
        self.assertEqual((self.review()["result"], self.ops()["status"]), ("pending", "active"))
        self.assertEqual(self.review()["cycle"], 2)  # an active cycle's review targets the next one
        self.consume("版B\n")
        self.file.write_text("版A\n", encoding="utf-8")
        again = self.review()
        self.assertEqual((again["result"], again["sha256"]), ("pending", self.sha("版A\n")))  # no known-hash set
        self.assertEqual(len(self.stored()), 2)

    def test_7b03_refusals_leave_the_consumption_position_unchanged(self):
        self.review()
        self.consume("版A\n")
        before = (self.directory / "ops.json").read_bytes()
        other = self.root / "other.md"
        other.write_text("別", encoding="utf-8")
        cases = [(other, "review_source_conflict")]
        for name, data in (("bad.md", b"\xff\xfe"), ("big.md", b"a" * (1 << 20) + b"b"), ("empty.md", b"")):
            (self.root / name).write_bytes(data)
        self.file.write_bytes(b"\xff\xfe")
        cases.append((None, "review_source_invalid"))
        self.file.write_bytes(b"a" * (1 << 20) + b"b")
        cases.append((None, "review_source_invalid"))
        self.file.unlink()
        cases.append((None, "review_source_invalid"))
        for file, code in cases:
            with self.subTest(code=code, file=file), self.assertRaises(ReviewError) as caught:
                self.review(file)
            self.assertEqual(caught.exception.code, code)
        self.assertEqual((self.directory / "ops.json").read_bytes(), before)
        self.assertEqual(self.stored(), [self.sha("版A\n") + ".md"])

    def test_7b03_a_crash_between_storing_and_saving_leaves_no_pending_and_retries_cleanly(self):
        with patch("deepalpha.workflow.review.save_ops", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                self.review()
        self.assertIsNone(self.ops())  # never managed, nothing saved
        self.assertEqual(self.stored(), [self.sha("版A\n") + ".md"])  # only the immutable copy
        self.assertEqual(self.review()["result"], "pending")
        self.assertEqual(self.review()["result"], "already_pending")
        self.assertEqual(len(self.stored()), 1)

    def test_7b03_two_concurrent_reviews_of_one_version_keep_one_pending(self):
        gate, results = Barrier(2), []

        def work():
            gate.wait()
            results.append(self.review()["result"])

        threads = [Thread(target=work) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), ["already_pending", "pending"])
        self.assertEqual((self.ops()["pending_source"]["sha256"], len(self.stored())), (self.sha("版A\n"), 1))

    def test_7b03_concurrent_different_versions_give_one_pending_and_one_review_pending(self):
        names = ["a.md", "b.md"]
        task = create_task(self.data, "手動", repeat="continuous")
        directory = task_directory(self.data, task)
        for name, text in zip(names, ("版A\n", "版B\n")):
            (self.root / name).write_text(text, encoding="utf-8")
        gate, results = Barrier(2), []

        def work(name):
            gate.wait()
            try:
                results.append(request_review(self.data, task, self.root / name, clock=self.clock)["result"])
            except ReviewError as exc:
                results.append(exc.code)

        threads = [Thread(target=work, args=(n,)) for n in names]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), ["pending", "review_pending"])
        self.assertIsNotNone(load_ops(directory)["pending_source"])

    def test_7b03_manual_file_is_accepted_without_a_watch_and_a_task_without_source_is_unchanged(self):
        task = create_task(self.data, "手動", repeat="continuous")
        self.assertEqual(request_review(self.data, task, clock=self.clock),
                         {"result": "unchanged", "cycle": 1, "sha256": None})
        got = request_review(self.data, task, self.file, clock=self.clock)
        self.assertEqual((got["result"], load_ops(task_directory(self.data, task))["pending_source"]["origin"]),
                         ("pending", {"kind": "manual", "name": "watch.md"}))
        with self.assertRaises(ReviewError) as caught:
            request_review(self.data, create_task(self.data, "once"), clock=self.clock)
        self.assertEqual(caught.exception.code, "review_not_continuous")


class ClockTests(ReviewBase):
    def waiting(self, closed="2026-05-01T09:00:00Z"):
        ops = new_ops(1, "waiting_review")
        ops.update(last_closed_cycle=1, reason="review_scheduled", next_review_at=due_time(closed, 24))
        save_ops(self.directory, ops)

    def test_7b03_due_time_is_utc_rfc3339_seconds_with_z(self):
        self.assertEqual(due_time("2026-05-01T09:00:00Z", 24), "2026-05-02T09:00:00Z")
        self.assertEqual(due_time("2026-12-31T23:59:59Z", 8760), "2027-12-31T23:59:59Z")
        jst = datetime(2026, 5, 1, 18, 0, 0, 999999, tzinfo=timezone(timedelta(hours=9)))
        self.assertEqual(format_utc(jst), "2026-05-01T09:00:00Z")
        with self.assertRaises(ValueError):
            format_utc(datetime(2026, 5, 1))

    def test_7b03_before_the_due_time_no_file_is_read_and_nothing_moves(self):
        self.waiting()
        before = (self.directory / "ops.json").read_bytes()
        with patch("deepalpha.workflow.review.read_source", side_effect=AssertionError("read")):
            got = periodic_review(self.data, self.task, clock=lambda: T0 + timedelta(hours=23))
        self.assertEqual(got["result"], "not_due")
        self.assertEqual((self.directory / "ops.json").read_bytes(), before)

    def test_7b03_due_without_change_moves_the_due_time_once_from_now(self):
        self.waiting()
        self.consume("版A\n")
        ops = self.ops()
        ops["status"] = "waiting_review"
        save_ops(self.directory, ops)
        now = T0 + timedelta(hours=24 * 5 + 3)  # several periods overdue: still no cycle
        got = periodic_review(self.data, self.task, clock=lambda: now)
        self.assertEqual(got["result"], "no_change")
        after = self.ops()
        self.assertEqual((after["reason"], after["next_review_at"], after["pending_source"]),
                         ("no_change", due_time(format_utc(now), 24), None))
        self.assertEqual(after["status"], "waiting_review")

    def test_7b03_due_with_a_change_saves_the_pending_and_keeps_the_due_time(self):
        self.waiting()
        due = self.ops()["next_review_at"]
        got = periodic_review(self.data, self.task, clock=lambda: T0 + timedelta(hours=30))
        self.assertEqual((got["result"], got["cycle"]), ("pending", 2))
        self.assertEqual(self.ops()["next_review_at"], due)
        later = periodic_review(self.data, self.task, clock=lambda: T0 + timedelta(hours=99))
        self.assertEqual(later["result"], "already_pending")

    def test_7b03_review_before_the_due_time_never_moves_it(self):
        self.waiting()
        due = self.ops()["next_review_at"]
        self.assertEqual(self.review()["result"], "pending")
        self.assertEqual(self.review()["result"], "already_pending")
        self.assertEqual(self.ops()["next_review_at"], due)

    def test_7b03_creation_settings(self):
        schedule = load_task(self.data, self.task)["schedule"]
        self.assertEqual(schedule, {"mode": "continuous", "max_cycles": None, "watch_file": str(self.file)})
        plain = load_task(self.data, create_task(self.data, "x", repeat="continuous"))["schedule"]
        self.assertEqual(plain, {"mode": "continuous", "max_cycles": None})  # unchanged bytes; 24 h by default
        for hours in (0, 8761, True, "5"):
            with self.subTest(hours=hours), self.assertRaises(InvalidRequest):
                create_task(self.data, "x", repeat="continuous", review_hours=hours)
        for kw in ({"watch_file": self.file}, {"review_hours": 3}):
            with self.assertRaises(InvalidRequest):
                create_task(self.data, "x", repeat="once", **kw)
        with self.assertRaises(InvalidRequest):
            create_task(self.data, "x", repeat="continuous", watch_file=self.root / "missing.md")
        got = create_task(self.data, "x", repeat="continuous", review_hours=8760)
        self.assertEqual(load_task(self.data, got)["schedule"]["review_hours"], 8760)


class BudgetTests(ReviewBase):
    attachments = 35

    def test_7b04_thirty_five_attachments_make_fifty_inputs_and_thirty_six_are_refused_before_registration(self):
        task = load_task(self.data, self.task)
        check_input_budget(task)
        state = {"cycle": 2, "slices": [], "origin": {"handoff": {"path": f"cycles/2/slices/{ROOT}/handoff.md"},
                                                      "material": {"path": f"cycles/2/slices/{ROOT}/review-source.md"}}}
        spec = thought_root_spec({**task, "task_id": self.task}, ROOT, state)
        paths = [i["path"] for i in spec["inputs"]]
        self.assertEqual((spec["inputs"][0]["role"], len(paths)), ("brief", 1 + 35 + 1 + 1))
        self.assertEqual(paths[-2:], [f"cycles/2/slices/{ROOT}/handoff.md", f"cycles/2/slices/{ROOT}/review-source.md"])
        self.assertEqual(len(paths) + 1 + 11, 50)  # + the previous decision and 11 child results
        over = load_task(self.data, create_task(self.data, "x", repeat="continuous", attachments=[self.attached] * 36))
        with self.assertRaises(SubmissionError) as caught:
            check_input_budget(over)
        self.assertEqual(caught.exception.code, "cycle_input_budget")
        counted = {**over, "schedule": {"mode": "count", "max_cycles": 3}}
        check_input_budget(counted)  # a counted task still allows 36


class FirstCycleTests(ReviewBase):
    def test_7b04_first_cycle_binds_the_watched_version_and_a_rewrite_changes_nothing_registered(self):
        ops = open_review_cycle(self.data, self.task, clock=self.clock)
        self.assertEqual((ops["status"], ops["current_cycle"], ops["transition"], ops["pending_source"]),
                         ("active", 1, None, None))
        sha = self.sha("版A\n")
        self.assertEqual(ops["consumed_source"], {"path": f"review/sources/{sha}.md", "sha256": sha, "bytes": 5})
        state = json.loads((self.directory / "cycles/1/state.json").read_text())
        origin = state["origin"]
        base = f"cycles/1/slices/{self.task}/review-source.md"
        self.assertEqual((origin["trigger"], origin["previous"], origin["handoff"], origin["material"]),
                         ("new_information", None, None, {"path": base, "sha256": sha, "bytes": 5, "kind": "watch",
                                          "name": "watch.md", "received_at": "2026-05-01T09:00:00Z"}))
        self.assertEqual((self.directory / base).read_bytes(), "版A\n".encode())
        task = {**load_task(self.data, self.task), "task_id": self.task}
        spec = thought_root_spec(task, self.task, state)
        self.assertEqual([i["role"] for i in spec["inputs"]], ["brief", "attachment", "material"])  # brief, attachment, source
        self.assertEqual(spec["inputs"][-1]["path"], base)
        self.file.write_text("版Z, rewritten\n", encoding="utf-8")  # the watched file moves on
        require_prepared(self.directory, task, 1, None)
        verify_origin(self.directory, origin)
        self.assertEqual((self.directory / base).read_bytes(), "版A\n".encode())
        self.assertIsNone(open_review_cycle(self.data, self.task, clock=self.clock))  # an opened cycle opens once
        (self.directory / base).write_text("tampered", encoding="utf-8")
        for call in (lambda: verify_origin(self.directory, origin), lambda: require_prepared(self.directory, task, 1, None)):
            with self.assertRaises(SubmissionError) as caught:
                call()
            self.assertEqual(caught.exception.code, "cycle_transition_conflict")

    def test_7b04_an_unprepared_first_cycle_with_a_watch_file_is_refused_before_registration(self):
        task = {**load_task(self.data, self.task), "task_id": self.task}
        with self.assertRaises(SubmissionError) as caught:
            require_prepared(self.directory, task, 1, None)
        self.assertEqual(caught.exception.code, "cycle_not_prepared")

    def test_7b04_a_crash_after_the_transition_resumes_with_the_same_root_and_source(self):
        with patch("deepalpha.workflow.review.prepare_cycle_inputs", side_effect=OSError("crash")):
            with self.assertRaises(OSError):
                open_review_cycle(self.data, self.task, clock=self.clock)
        saved = self.ops()["transition"]
        self.assertEqual((saved["cycle"], saved["root_slice_id"], saved["trigger"]), (1, self.task, "new_information"))
        self.file.write_text("later\n", encoding="utf-8")  # the saved version is used, not the file now
        ops = open_review_cycle(self.data, self.task, clock=self.clock)
        self.assertEqual(ops["consumed_source"]["sha256"], self.sha("版A\n"))
        self.assertEqual(ops["pending_source"]["sha256"] if ops["pending_source"] else None, None)


class LaterCycleTests(TestCase):
    def setUp(self):
        guard = forbid_network()
        guard.__enter__()
        self.addCleanup(guard.__exit__, None, None, None)
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        case = self.case = Scenario(Path(tmp.name))
        self.data = case.root / "data"
        case.task = create_task(self.data, "夜間開館の配置は？", repeat="2", attachments=[case.source])
        self.directory = case.directory = self.data / "tasks" / case.task
        case.use_cycle(1)
        env = patch.dict(os.environ, {"LOCK_TASK": case.task, "LOCK_CYCLE": "auto", "STOP_AFTER": ""})
        env.start()
        self.addCleanup(env.stop)
        script = multi_script([["夜勤の配置人数"], []])
        run_counted(self.data, case.task, config=case.config, project_id="test", command=FAKE, poll_seconds=0.5,
                    sleep=Responder(case, script, "", follow=True))
        # Rewind to "cycle 1 closed, waiting for review" and make the task continuous (a test-only shortcut).
        import shutil
        shutil.rmtree(self.directory / "cycles/2")
        (self.directory / "schedule.json").write_text(json.dumps({"mode": "continuous", "max_cycles": None}) + "\n")
        ops = new_ops(1, "waiting_review")
        ops.update(last_closed_cycle=1, reason="review_scheduled", next_review_at="2026-05-02T09:00:00Z")
        save_ops(self.directory, ops)
        self.source = case.root / "new.md"
        self.source.write_text("夜勤は4人と公表された\n", encoding="utf-8")

    def test_7b04_next_cycle_gets_handoff_then_review_source_and_the_report_can_cite_the_original(self):
        data, task = self.data, self.case.task
        self.assertEqual(request_review(data, task, self.source, clock=lambda: T0)["result"], "pending")
        ops = open_review_cycle(data, task, clock=lambda: T0)
        self.assertEqual((ops["status"], ops["current_cycle"], ops["pending_source"]), ("active", 2, None))
        state = json.loads((self.directory / "cycles/2/state.json").read_text())
        origin = state["origin"]
        root = origin["root_slice_id"]
        self.assertNotEqual(root, task)
        text = self.source.read_bytes()
        sha = hashlib.sha256(text).hexdigest()
        self.assertEqual(origin["material"], {"path": f"cycles/2/slices/{root}/review-source.md", "sha256": sha,
                                              "bytes": len(text), "kind": "manual", "name": "new.md",
                                              "received_at": "2026-05-01T09:00:00Z"})
        self.assertEqual((origin["trigger"], origin["handoff"]["path"]), ("new_information", f"cycles/2/slices/{root}/handoff.md"))
        self.assertEqual((self.directory / f"review/sources/{sha}.md").read_bytes(), text)
        loaded = {**load_task(data, task), "task_id": task}
        spec = thought_root_spec(loaded, root, state)
        self.assertEqual([i["path"] for i in spec["inputs"]][-2:], [origin["handoff"]["path"], origin["material"]["path"]])
        self.assertEqual(spec["inputs"][-1]["label"], "見直しの新資料")
        require_prepared(self.directory, loaded, 2, root)
        self.source.write_text("書き換え\n", encoding="utf-8")  # a later rewrite leaves the registered input alone
        verify_origin(self.directory, origin)
        fake = {"cycle": 2, "tree": {"root_node_id": "n"}, "applied_decisions": [],
                "nodes": {"n": {"inputs": [origin["handoff"]["path"], origin["material"]["path"]], "kind": "thought",
                                "status": "answered", "result_path": None}}}
        self.assertTrue(evidence_reachable(self.directory, fake, [origin["material"]["path"]]))
        self.assertFalse(evidence_reachable(self.directory, fake, [origin["handoff"]["path"]]))  # never alone
