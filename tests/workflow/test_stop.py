"""stop and drain (7C-05, 7C-06): one immutable record, no new key afterwards, late arrivals only listed."""

import hashlib
import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

from deepalpha.gleaner import GleanerError, SubmissionError
from deepalpha.workflow import (
    advance_tree, collect_task, drain_task, request_review, run_continuous, run_cycle, run_task, stop_task, submit_task,
)
from deepalpha.workflow import multi_cycle, register, run as run_module
from deepalpha.workspace import ReviewError, publish_stop

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE
from support.auto import Responder, multi_script, script
from support.fleet import Fleet


class StopTests(Fleet):
    def register(self, task, register_it=True):
        submit_task(self.data, task, config=self.case.config, project_id="test", command=FAKE, kind="thought",
                    purpose="single_cycle", register=register_it)

    def waiting_review(self):
        task = self.create(repeat="continuous")
        case = self.at(task)
        responder = Responder(case, multi_script(["夜勤の配置人数"]), "", follow=True)
        with patch.dict(os.environ, {"LOCK_TASK": task, "LOCK_CYCLE": "auto"}):
            result = run_continuous(self.data, task, config=case.config, project_id="test", command=FAKE,
                                    poll_seconds=0.5, sleep=responder)
        self.assertEqual(result["status"], "waiting_review")
        return task

    def test_7c05_stop_twice_and_every_entry_refuses_a_new_key(self):
        unregistered, prepared, queued, active = self.first, self.create(), self.create(), self.create()
        self.register(prepared, register_it=False)
        self.register(queued)
        self.register(active)
        self.at(active)
        self.case.status(active, "active", 1)
        review = self.waiting_review()
        tasks = [unregistered, prepared, queued, active, review]
        keys = len(self.keys())
        records = {t: stop_task(self.data, t) for t in tasks}
        for task in tasks:
            self.assertEqual(stop_task(self.data, task), records[task])
            self.assertEqual(len(list(self.directory(task).glob("stop.json"))), 1)
            self.assertEqual(self.read(task, "ops.json")["status"], "stopped")
            self.assertEqual(self.read(task, "ops.json")["reason"], "user_stopped")
        self.assertEqual([k["key"] for k in records[prepared]["prepared"]],
                         [self.read(prepared, "cycles/1/submission.json")["idempotency_key"]])
        self.assertEqual([r["gleaner_task_id"] for r in records[queued]["registered"]],
                         [self.read(queued, "cycles/1/submission.json")["gleaner_task_id"]])
        self.assertEqual(records[unregistered]["prepared"] + records[unregistered]["registered"], [])
        self.assertIsNotNone(records[review]["report"])
        for task in tasks:
            self.assertEqual(run_task(self.data, task, config=self.case.config, project_id="test", command=FAKE)["status"],
                             "stopped")
            for entry in (lambda: submit_task(self.data, task, config=self.case.config, project_id="test",
                                              command=FAKE, kind="thought", purpose="single_cycle"),
                          lambda: advance_tree(self.data, task, command=FAKE),
                          lambda: collect_task(self.data, task, command=FAKE)):
                with self.assertRaises(SubmissionError) as caught:
                    entry()
                self.assertEqual(caught.exception.code, "task_stopped")
        with self.assertRaises(ReviewError) as caught:
            request_review(self.data, review)
        self.assertEqual(caught.exception.code, "task_stopped")
        result = self.dispatch(turns=3)
        self.assertEqual((result["status"], result["opportunities"]), ("idle", []))
        self.assertTrue({"stopped"} <= {e["reason"] for e in result["excluded"]})
        self.assertEqual(len(self.keys()), keys)
        for task in tasks:  # a stopped task is still queried
            self.assertEqual(self.read(task, "stop.json"), records[task])

    def test_7c05_late_arrival_is_listed_and_not_applied(self):
        queued, active = self.first, self.create()
        for task in (queued, active):
            self.register(task)
        stopped = {t: stop_task(self.data, t) for t in (queued, active)}
        before = {t: (self.directory(t) / "cycles/1/state.json").read_bytes() for t in (queued, active)}
        self.at(active)
        self.case.status(active, "active", 1)
        self.at(queued)
        self.case.complete(queued, "answer", answer="遅い答え")
        out = drain_task(self.data, queued, command=FAKE)
        self.assertEqual([(r["gleaner_task_id"], r["state"]) for r in out["terminal"]],
                         [(stopped[queued]["registered"][0]["gleaner_task_id"], "succeeded")])
        self.assertEqual(out["outstanding"], [])
        out = drain_task(self.data, active, command=FAKE)
        self.assertEqual([r["state"] for r in out["outstanding"]], ["active"])
        for task in (queued, active):
            self.assertEqual((self.directory(task) / "cycles/1/state.json").read_bytes(), before[task])
            self.assertFalse((self.directory(task) / "cycles/1/report.md").exists())
            self.assertFalse((self.directory(task) / "cycles/2").exists())
        self.assertEqual(len(self.keys()), 2)

    def test_7c05_advance_under_way_checks_stop_before_each_registration(self):
        case = self.at(self.first)
        self.dispatch()
        case.complete(self.first, "spawn", [("thought", "背景0", (1, 2))])
        self.dispatch()
        pre = case.node("背景0")["slice_id"]
        case.complete(pre, "spawn", [("research", f"質問{i}", 1) for i in range(4)])
        before, real = len(self.keys()), register.register_submission

        def accepted_then_stop(record, command):
            answer = real(record, command)
            publish_stop(self.directory(self.first), {"version": 1, "cycle": 1})  # the stop lands mid-advance
            return answer

        with patch.object(register, "register_submission", accepted_then_stop):
            advance_tree(self.data, self.first, command=FAKE)
        self.assertEqual(len(self.keys()), before + 1)  # the first registration was under way, no other follows

    def test_7c06_lost_answer_stays_unknown_with_its_key_and_drain_never_resends(self):
        self.faults({"command": "enqueue", "kind": "lost_response", "slice": self.first, "times": 1})
        result = self.dispatch()
        self.assertEqual([e["reason"] for e in result["errors"]], ["command_failed"])
        key = self.keys()[0]
        record = stop_task(self.data, self.first)
        self.assertEqual([u["key"] for u in record["unknown"]], [key])
        self.assertEqual((record["prepared"], record["registered"]), ([], []))
        calls = len(self.calls())
        drained = drain_task(self.data, self.first, command=FAKE)
        self.assertEqual([u["key"] for u in drained["unknown"]], [key])
        self.assertEqual((drained["outstanding"], drained["terminal"]), ([], []))
        self.assertEqual((len(self.calls()), self.keys(), len(self.calls("status"))), (calls, [key], 0))
        self.assertEqual(self.read(self.first, "drain.json")["unknown"], drained["unknown"])

    def test_7c06_a_cycle_closed_just_before_stop_keeps_closed_and_its_report(self):
        task = self.create()
        case = self.at(task)
        responder = Responder(case, script, "対象は中央館。")
        closed = run_cycle(self.data, task, config=case.config, project_id="test", command=FAKE,
                           poll_seconds=0.01, sleep=responder)
        self.assertEqual(closed["status"], "closed")
        report = self.directory(task) / "cycles/1/report.md"
        data = report.read_bytes()
        result = stop_task(self.data, task)
        self.assertEqual((result["status"], result["report"], result["report_sha256"]),
                         ("closed", closed["report"], hashlib.sha256(data).hexdigest()))
        self.assertEqual(report.read_bytes(), data)
        self.assertFalse((self.directory(task) / "stop.json").exists())
        self.assertEqual(run_task(self.data, task, command=FAKE)["status"], "closed")
        with self.assertRaises(SubmissionError) as caught:
            drain_task(self.data, task, command=FAKE)
        self.assertEqual(caught.exception.code, "task_not_stopped")

    def test_7c05_a_task_without_ops_json_is_adopted_by_stop_not_before(self):
        task = self.create()
        self.assertFalse((self.directory(task) / "ops.json").exists())
        stop_task(self.data, task)
        self.assertEqual(self.read(task, "ops.json")["status"], "stopped")
        old = self.create()
        record = self.read(old, "task.json")
        (self.directory(old) / "task.json").write_text(json.dumps({k: record[k] for k in ("task_id", "request", "status")}))
        with self.assertRaises(SubmissionError) as caught:
            stop_task(self.data, old)  # a 1A record gets no invented cycle
        self.assertEqual(caught.exception.code, "unsupported_task_format")
        self.assertFalse((self.directory(old) / "ops.json").exists())

    def _run(self, task, **options):
        return run_task(self.data, task, config=self.case.config, project_id="test", command=FAKE,
                        poll_seconds=0.01, sleep=Responder(self.at(task), script, "対象は中央館。"), **options)

    def test_7c05_a_stop_between_the_last_decision_and_the_closing_makes_no_report(self):
        task, real = self.create(), run_module.close_cycle

        def stop_first(*args, **kwargs):
            stop_task(self.data, task)
            return real(*args, **kwargs)

        with patch.object(run_module, "close_cycle", stop_first):
            result = self._run(task)
        self.assertEqual((result["status"], result["reason"]), ("stopped", "user_stopped"))
        self.assertFalse((self.directory(task) / "cycles/1/report.md").exists())
        self.assertEqual(self.read(task, "ops.json")["status"], "stopped")

    def test_7c06_a_counted_cycle_closed_before_its_task_moved_keeps_its_report(self):
        for repeat, status in (("2", "closed"), ("continuous", "stopped")):
            with self.subTest(repeat=repeat):
                task, real, got = self.create(repeat=repeat), multi_cycle._settle, []

                def stop_first(*args, **kwargs):
                    got.append(stop_task(self.data, task))
                    return real(*args, **kwargs)

                with patch.object(multi_cycle, "_settle", stop_first):
                    result = self._run(task)
                ops = self.read(task, "ops.json")
                report = self.directory(task) / "cycles/1/report.md"
                digest = hashlib.sha256(report.read_bytes()).hexdigest()
                self.assertEqual(ops["last_closed_cycle"], 1)
                if ops["status"] == "closed":  # the outcome was final: the stop found a closed task
                    self.assertEqual((got[0]["status"], got[0]["report_sha256"], result["status"]), ("closed", digest, "closed"))
                else:
                    self.assertEqual((ops["status"], got[0]["report"]["sha256"], result["status"]), ("stopped", digest, "stopped"))
                self.assertFalse((self.directory(task) / "cycles/2").exists())

    def test_7c06_an_answer_lost_by_run_or_advance_is_unknown_too(self):
        self.faults({"command": "enqueue", "kind": "lost_response", "slice": self.first, "times": 1})
        with self.assertRaises(GleanerError):
            self.register(self.first)
        record = stop_task(self.data, self.first)
        self.assertEqual(([u["key"] for u in record["unknown"]], record["prepared"]), (self.keys(self.first), []))
        task = self.create()
        case = self.at(task)
        self.register(task)
        case.complete(task, "spawn", [("thought", "背景0", 1)])
        lost = GleanerError("lost", code="command_failed", transient=True)
        with patch.object(register, "register_submission", side_effect=lost), self.assertRaises(GleanerError):
            advance_tree(self.data, task, command=FAKE)
        child = case.node("背景0")["slice_id"]
        record = stop_task(self.data, task)
        self.assertEqual(([u["slice_id"] for u in record["unknown"]], record["prepared"]), ([child], []))
        self.assertIn("運用状態: 第1周 stopped", (self.directory(task) / "context.md").read_text())
