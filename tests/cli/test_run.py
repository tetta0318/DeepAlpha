"""Drive the run command through separate CLI processes with a stateful fake Gleaner."""

import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE, Scenario, catalog_bytes, put, snapshot
from support.auto import Responder, script
from support.fake_web import fixture_web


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


URL = "https://stats.example.go.jp/table"
GONE = "https://stats.example.go.jp/gone"


class RunReportTests(TestCase):
    """run on a version 2 cycle: the final JSON, the report and its interruptions (6A-20, 6A-21)."""

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.start(tmp.name)

    def start(self, root):
        self.case = case = Scenario(Path(root))
        case.v2 = True
        self.catalog = case.root / "sources.json"
        self.catalog.write_bytes(catalog_bytes())
        case.env = {"DEEPALPHA_WEB_FIXTURE": str(fixture_web(case.root, {URL: "<title>人口表</title><p>人口は100人</p>",
                                                                          GONE: 404}))}
        case.task = case.cli("create", "夜間開館は？", "--attach", str(case.root / "short.md")).stdout.strip()
        case.directory = case.root / "data/tasks" / case.task
        case.cycle = case.directory / "cycles/1"
        case.root_id = case.task
        self.path = case.cycle / "report.md"
        self.run_cli("--max-steps", "1", first=True)

    def run_cli(self, *extra, first=False, stop_at=None):
        args = ["run", self.case.task, "--gleaner-command", FAKE, "--poll-seconds", "0.01", *extra]
        if first:
            args += ["--gleaner-config", str(self.case.config), "--project-id", "test", "--sources", str(self.catalog)]
        return self.case.cli(*args, check=False, stop_at=stop_at)

    def settle(self, **options):
        return self.run_cli("--max-steps", "3", **options)

    def sid(self, question):
        return self.case.node(question)["slice_id"]

    def index(self, sid, path):
        entry = next(s for s in self.case.state["slices"] if s["slice_id"] == sid)
        return [i["path"] for i in entry["inputs"]].index(path)

    def ready(self):
        """Drive the cycle until the root has answered in its third round; the next run closes it."""
        case = self.case
        case.complete(case.root_id, "spawn", [("thought", "背景", 1)])
        self.settle()
        case.complete(self.sid("背景"), "spawn", [("acquire", "表", None, {"type": "page", "source": "gov-stats", "url": URL}),
                                                  ("acquire", "無い", None, {"type": "page", "source": "gov-stats", "url": GONE})])
        self.settle()
        page, pre = case.node("表")["result_path"], self.sid("背景")
        case.complete(pre, "answer")
        case.edit_decision(pre, lambda d, refs: d.update(
            evidence=[{"source": refs[self.index(pre, page)], "note": "表"}],
            claims=[{"statement": "人口は100人", "basis": "fact", "sources": [refs[self.index(pre, page)]]}]))
        self.settle()
        case.complete(case.state["nodes"][case.root_id]["slice_id"], "spawn", [("thought", "検討", 1)])
        self.settle()
        case.complete(self.sid("検討"), "answer")
        self.settle()
        root, result = case.state["nodes"][case.root_id]["slice_id"], case.node("背景")["result_path"]
        case.complete(root, "answer")
        case.edit_decision(root, lambda d, refs: d.update(
            evidence=[{"source": refs[self.index(root, result)], "note": "背景"}],
            claims=[{"statement": "人口は100人", "basis": "fact", "sources": [refs[self.index(root, result)]]}]))

    def test_final_json_counts_and_rerun(self):  # 6A-20
        self.ready()
        done = self.settle()
        self.assertEqual(done.returncode, 0, done.stderr)
        result = json.loads(done.stdout)
        self.assertEqual((result["status"], result["kind"], result["retrieved"], result["unobtainable"]),
                         ("closed", "answered", 1, 1))
        text = self.path.read_text()
        self.assertIn("## 主張と根拠\n\n- [事実] 人口は100人 — [取得「人口表」](fetches/", text)
        self.assertIn(f"- {GONE} — ページが見つからない（acquire_not_found、HTTP 404、試行 1回）", text)
        again = self.run_cli()
        self.assertEqual((again.returncode, json.loads(again.stdout)), (0, {**result, "steps": 0}))

    def test_interruptions_leave_a_report_that_a_rerun_accepts(self):  # 6A-20
        for point in ("report.written", "report.closed"):
            with self.subTest(point=point):
                with TemporaryDirectory() as tmp:
                    self.start(tmp)
                    self.ready()
                    stopped = self.settle(stop_at=point)
                    self.assertEqual(stopped.returncode, 86, stopped.stderr)
                    first = self.path.read_bytes()
                    status = self.case.state["single_cycle"]["status"]
                    self.assertEqual(status, "active" if point == "report.written" else "closed")
                    done = self.settle()
                    self.assertEqual(done.returncode, 0, done.stderr)
                    self.assertEqual(self.path.read_bytes(), first)
                    cycle = self.case.state["single_cycle"]
                    self.assertEqual((cycle["status"], cycle["report"]["sha256"]), ("closed", json.loads(done.stdout)["report_sha256"]))

    def test_6a21_changed_record_exits_one_without_a_report(self):  # 6A-21
        self.ready()
        fetch = self.case.node("表")["fetch_id"]
        text = self.case.cycle / "fetches" / fetch / "text.md"
        text.write_text(text.read_text() + "改ざん")
        done = self.settle()
        self.assertEqual(done.returncode, 1)
        self.assertIn("fetch_record_changed", done.stderr)
        self.assertFalse(self.path.exists())
        self.assertEqual(self.case.state["single_cycle"]["status"], "active")


# --- 7A-06 to 7A-09: counted tasks through separate CLI processes ---
from concurrent.futures import ThreadPoolExecutor

from support.auto import multi_script

OPEN_QUESTION = ["夜勤の配置人数"]


class CountedCliTests(TestCase):
    def start(self, root, *create, script=None):
        self.case = case = Scenario(Path(root))
        case.env = {"LOCK_CYCLE": "auto"}  # the fake checks the lock of the cycle ops.json publishes
        case.task = case.cli("create", "夜間開館の配置は？", "--attach", str(case.source), *create).stdout.strip()
        case.directory = case.root / "data/tasks" / case.task
        case.use_cycle(1)
        self.responder = Responder(case, script or multi_script([OPEN_QUESTION, []]), "", follow=True)

    def run_cli(self, *extra, stop_at=None):
        args = ["run", self.case.task, "--gleaner-command", FAKE, "--poll-seconds", "0.01",
                "--gleaner-config", str(self.case.config), "--project-id", "test", *extra]
        return self.case.cli(*args, check=False, stop_at=stop_at)

    def closed_cycles(self):
        path = self.case.directory / "ops.json"
        return json.loads(path.read_text())["last_closed_cycle"] if path.exists() else None

    def drive(self, *extra, stop_at=None, budget="3", limit=80, after_first=False):
        """Alternate the fake Gleaner and ``run``; ``after_first`` arms the stop only once cycle 1 is closed."""
        for _ in range(limit):
            self.responder()
            armed = stop_at if not after_first or self.closed_cycles() == 1 else None
            done = self.run_cli("--max-steps", budget, *extra, stop_at=armed)
            if done.returncode != 2:
                return done
        self.fail("The run did not finish.")

    def queue(self):
        queue = self.case.root / "queue.json"
        return list(json.loads(queue.read_text())) if queue.exists() else []

    def state(self, number):
        return json.loads((self.case.directory / f"cycles/{number}/state.json").read_text())

    def test_7a06_three_cycle_conditions_reports_and_tree(self):
        with TemporaryDirectory() as tmp:
            self.start(tmp, "--cycles", "3", "--effort", "detailed", "--format", "ranking")
            task = json.loads(self.case.cli("show", self.case.task).stdout)
            self.assertEqual((task["schedule"], task["effort"], task["format"]),
                             ({"mode": "count", "max_cycles": 3}, "detailed", "ranking"))
            done = self.drive()
            self.assertEqual(done.returncode, 0, done.stderr)
            result = json.loads(done.stdout)
            self.assertEqual((result["status"], result["reason"], result["cycle"], result["kind"]),
                             ("closed", "sufficient", 2, "answered"))
            self.assertFalse((self.case.directory / "cycles/3").exists())
            self.assertFalse([k for k in self.queue() if f":{self.case.task}:3:" in k])
            self.assertEqual(self.state(2)["outcome"]["report"]["sha256"], result["report_sha256"])
            shown = json.loads(self.case.cli("show", self.case.task).stdout)
            self.assertEqual((shown["ops_status"], shown["reason"], shown["cycle"], shown["latest_report"]),
                             ("closed", "sufficient", 2, "cycles/2/report.md"))
            context = (self.case.directory / "context.md").read_bytes()
            self.assertTrue(json.loads(self.case.cli("tree", self.case.task).stdout)["tree_path"].endswith("cycles/2/tree.md"))
            old = json.loads(self.case.cli("tree", self.case.task, "--cycle", "1").stdout)
            self.assertTrue(old["tree_path"].endswith("cycles/1/tree.md"))
            self.assertEqual((self.case.directory / "context.md").read_bytes(), context)  # no rewind

    def test_7a07_cycle_limit_exits_zero_with_the_open_question(self):
        with TemporaryDirectory() as tmp:
            self.start(tmp, "--cycles", "2", script=multi_script([OPEN_QUESTION]))
            done = self.drive()
            self.assertEqual(done.returncode, 0, done.stderr)
            result = json.loads(done.stdout)
            self.assertEqual((result["status"], result["reason"], result["cycle"]), ("closed", "cycle_limit", 2))
            self.assertIn("夜勤の配置人数", (self.case.directory / "cycles/2/report.md").read_text())
            self.assertFalse((self.case.directory / "cycles/3").exists())

    def test_7a07_failed_tree_exits_one_without_a_report(self):
        with TemporaryDirectory() as tmp:
            self.start(tmp, "--repeat", "2", script=multi_script(fail=True))
            done = self.drive()
            self.assertEqual(done.returncode, 1, done.stderr)
            self.assertIn("The tree is", done.stderr)
            self.assertFalse((self.case.directory / "cycles/1/report.md").exists())

    def test_7a08_cycles_alias_and_unsupported_counts(self):
        with TemporaryDirectory() as tmp:
            case = Scenario(Path(tmp))
            args = ("create", "調査", "--attach", str(case.source))

            def show(*extra):
                done = case.cli(*args, *extra)
                record = json.loads(case.cli("show", done.stdout.strip()).stdout)
                return {k: v for k, v in record.items() if k != "task_id"}

            self.assertEqual(show("--cycles", "1"), show("--repeat", "once"))
            self.assertEqual(show("--cycles", "2")["schedule"], {"mode": "count", "max_cycles": 2})
            self.assertEqual(show("--cycles", "3")["schedule"], {"mode": "count", "max_cycles": 3})
            for bad in (("--cycles", "4"), ("--cycles", "0"), ("--cycles", "2", "--repeat", "2")):
                self.assertEqual(case.cli(*args, *bad, check=False).returncode, 2, bad)
            task = case.cli(*args, "--repeat", "4").stdout.strip()  # kept as 4, not rounded to 3
            self.assertEqual(json.loads(case.cli("show", task).stdout)["schedule"], {"mode": "count", "max_cycles": 4})
            done = case.cli("run", task, "--gleaner-command", FAKE, "--gleaner-config", str(case.config),
                            "--project-id", "test", check=False)
            self.assertEqual(done.returncode, 1)
            self.assertIn("cycle_count_unsupported", done.stderr)
            self.assertIn(task, done.stderr)
            self.assertEqual(done.stdout, "")
            self.assertFalse((case.root / "queue.json").exists())
            self.assertEqual(sorted(p.name for p in (case.root / "data/tasks" / task / "cycles/1").iterdir()), ["state.json"])
            self.assertFalse((case.root / "data/tasks" / task / "ops.json").exists())

    def test_7a09_budget_of_one_ends_with_exit_two_and_resumes_without_redoing_cycle_one(self):
        with TemporaryDirectory() as tmp:
            self.start(tmp, "--cycles", "3")
            for _ in range(80):
                self.responder()
                done = self.run_cli("--max-steps", "1")
                if done.returncode == 2 and json.loads(done.stdout).get("reason") == "questions_remain":
                    break
            result = json.loads(done.stdout)
            self.assertEqual((done.returncode, result["status"], result["cycle"]), (2, "step_limit", 1))
            self.assertEqual(self.state(1)["outcome"]["report"]["sha256"], result["report_sha256"])
            before = self.queue()
            self.assertFalse((self.case.directory / "cycles/2").exists())
            self.assertEqual(json.loads(self.case.cli("show", self.case.task).stdout)["ops_status"], "next_cycle")
            self.responder()
            again = self.run_cli("--max-steps", "1")
            self.assertEqual(again.returncode, 2)
            self.assertTrue((self.case.directory / "cycles/2").is_dir())
            self.assertEqual([k for k in self.queue() if ":1:" in k], [k for k in before if ":1:" in k])

    def test_7a09_every_stop_point_resumes_to_one_root_and_one_report_hash(self):
        for point in ("report.written", "report.closed", "ops.closed", "ops.transition_saved",
                      "ops.cycle_prepared", "ops.cycle_opened", "submit.recorded"):  # the last: second root accepted
            with self.subTest(point=point), TemporaryDirectory() as tmp:
                self.start(tmp, "--cycles", "3")
                stopped = self.drive(stop_at=point, after_first=point == "submit.recorded",
                                    budget="1" if point == "submit.recorded" else "3")  # cycle 1 closes on a budget's last step
                self.assertEqual(stopped.returncode, 86, (stopped.stdout, stopped.stderr))
                first_keys = [k for k in self.queue() if ":1:" in k]
                with ThreadPoolExecutor(2) as pool:  # two processes resume the same task together
                    jobs = [pool.submit(self.run_cli, "--max-steps", "3") for _ in range(2)]
                    codes = [job.result().returncode for job in jobs]
                self.assertTrue(all(code in (0, 2) for code in codes), codes)
                done = self.drive()
                self.assertEqual(done.returncode, 0, done.stderr)
                state = self.state(2)
                root = state["origin"]["root_slice_id"]
                self.assertEqual(state["tree"]["root_node_id"], root)
                self.assertEqual(len([k for k in self.queue() if k.startswith(f"deepalpha:{self.case.task}:2:") and k.endswith(root)]), 1)
                self.assertEqual([k for k in self.queue() if ":1:" in k], first_keys)  # cycle 1 not redone
                report = hashlib.sha256((self.case.directory / "cycles/1/report.md").read_bytes()).hexdigest()
                self.assertEqual(state["origin"]["previous"]["report"]["sha256"], report)
                ops = json.loads((self.case.directory / "ops.json").read_text())
                self.assertEqual((ops["status"], ops["transition"]), ("closed", None))
                self.assertEqual(len(list((self.case.directory / "cycles").iterdir())), 2)
