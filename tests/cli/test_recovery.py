"""Verify named process stops, replay, and recovery invariants against a local fake."""

from concurrent.futures import ThreadPoolExecutor
from itertools import product
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from deepalpha.failpoint import POINTS
from support import Scenario, put, read
from support.invariants import Task, reference_of, violations
from support.recovery import CONDITIONS, Driver, reference_case


def snapshot(directory):
    return {p.relative_to(directory): p.read_bytes() for p in directory.rglob("*") if p.is_file()}


def root_log(case):
    path = case.root / "calls.jsonl"
    calls = map(json.loads, path.read_text().splitlines()) if path.exists() else []
    return [c["result"] for c in calls if c["command"] == "enqueue" and c["key"].endswith(":" + case.task)]


def orphans(case):
    known = set(case.state["nodes"]) | {s["slice_id"] for s in case.state["slices"]}
    return {p.name for p in (case.cycle / "slices").iterdir()} - known


class RecoveryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        case = cls.baseline = reference_case(tmp.name)
        Driver(case).finish()
        cls.reference = reference_of(case.root, case.directory)
        errors = violations(case.root, case.directory)
        if errors:
            raise AssertionError(errors)

    def finish(self, driver):
        driver.finish()
        self.assertEqual(driver.runs[-1], 0)
        self.assert_clean(driver.case)

    def assert_clean(self, case):
        self.assertEqual(violations(case.root, case.directory, reference=self.reference), [])

    def test_5a01_cli_validation_and_occurrence(self):
        for value, code, prepared in [(None, 0, 0), ("", 0, 0), ("advance.prepared", 86, 1),
                                      ("advance.prepared#2", 86, 2), ("advance.prepared#0", 1, 0),
                                      ("advance.unknown", 1, 0), ("x#y", 1, 0)]:
            with self.subTest(value=value), TemporaryDirectory() as tmp:
                case = Scenario(Path(tmp))
                case.submit()
                case.complete(case.root_id, "spawn", [("research", "A", 1), ("research", "B", 1)])
                before = snapshot(case.directory)
                done = case.advance(check=False, stop_at=value)
                self.assertEqual(done.returncode, code, done.stderr)
                if code == 1:
                    self.assertIn("DEEPALPHA_STOP_AT", done.stderr)
                    self.assertEqual(snapshot(case.directory), before)
                    continue
                statuses = [s["status"] for s in case.state["slices"][1:]]
                self.assertEqual(statuses, ["prepared"] * prepared if code == 86 else ["submitted"] * 2)

    def test_5a02_root_replay(self):
        def exercise(point):
            with TemporaryDirectory() as tmp:
                case = reference_case(tmp)
                driver = Driver(case)
                lost = point == "lost_response"
                if lost:
                    put(case.root / "faults.json", [{"command": "enqueue", "slice": case.task,
                                                     "kind": point, "times": 1}])
                done = driver.run("--max-steps", "1", stop_at="" if lost else point)
                self.assertEqual(done.returncode, 1 if lost else 86, done.stderr)
                accepted = point in ("submit.enqueued", "submit.recorded", "lost_response")
                self.assertEqual(root_log(case), ["stored"] if accepted else [])
                self.finish(driver)
                self.assertEqual(case.state["tree"]["root_node_id"], case.task)
                self.assertEqual(root_log(case), ["stored", "duplicate"] if lost or point == "submit.enqueued"
                                 else ["stored"])

        points = ["submit.reserved", "workspace.submission_saved", "submit.prepared",
                  "submit.enqueued", "submit.recorded", "lost_response"]
        with ThreadPoolExecutor(len(points)) as pool:
            jobs = {point: pool.submit(exercise, point) for point in points}
            for point, job in jobs.items():
                with self.subTest(point=point):
                    job.result()

    def test_5a03_stop_sweep(self):
        names = sorted(p for p in POINTS if not p.startswith(("submit.", "acquire.", "ops.", "dispatch.", "stop.", "event.")) and p != "advance.digests_planned")
        combinations = list(product(names, CONDITIONS, (1, 2)))

        def exercise(combo):
            name, condition, count = combo
            with TemporaryDirectory() as tmp:
                case = reference_case(tmp)
                driver = Driver(case)
                fired = driver.finish((condition, f"{name}#{count}"))
                self.assertEqual(driver.runs[-1], 0, combo)
                self.assert_clean(case)
                return fired

        missed = []
        fired_names = set()
        with ThreadPoolExecutor(max_workers=8) as pool:
            futures = [pool.submit(exercise, combo) for combo in combinations]
            for combo, future in zip(combinations, futures):
                with self.subTest(combo=combo):
                    if future.result():
                        fired_names.add(combo[0])
                    else:
                        missed.append(combo)
        for condition in CONDITIONS:
            missing = [f"{name}#{k}" for name, target, k in missed if condition == target]
            print(f"5A-03 {condition} never fired: {', '.join(missing)}", flush=True)
        self.assertEqual(fired_names, set(names))
        self.assertNotIn(("workspace.submission_saved", "T0", 1), missed)

    def test_5a11_prepare_replay(self):
        for target, point in [("T0", "advance.files_prepared"), ("T-resume", "advance.files_prepared"),
                              ("T-resume", "advance.prepared")]:
            with self.subTest(target=target, point=point), TemporaryDirectory() as tmp:
                case = reference_case(tmp)
                driver = Driver(case)
                self.assertTrue(driver.finish((target, point), halt=True))
                entries = case.state["slices"]
                if target == "T0":
                    child, = read(case.cycle / "slices" / case.task / "next.json")["children"]
                    sid = child["slice_id"]
                    self.assertIn(sid, case.state["nodes"])
                elif point == "advance.prepared":
                    sid, = [e["slice_id"] for e in entries if e["status"] == "prepared"]
                else:
                    sid, = orphans(case)
                path = case.cycle / "slices" / sid
                frozen = {name: (path / name).read_bytes() for name in ("spec.json", "brief.md")}
                pending = read(path / "submission.json")
                self.assertIsNone(pending["gleaner_task_id"])
                case.advance()
                self.assertEqual(frozen, {name: (path / name).read_bytes() for name in frozen})
                orphaned = target == "T-resume" and point == "advance.files_prepared"
                self.assertEqual(orphans(case), {sid} if orphaned else set())
                if orphaned:
                    self.assertNotIn(pending["idempotency_key"], read(case.root / "queue.json"))
                    self.assertNotIn(sid, (case.cycle / "tree.md").read_text())
                else:
                    saved = read(path / "submission.json")
                    self.assertTrue(saved["gleaner_task_id"])
                    self.assertEqual({**saved, "gleaner_task_id": None}, pending)
                    self.assertIn(sid, [s["slice_id"] for s in case.state["slices"] if s["status"] == "submitted"])
                if target == "T-resume":
                    node_id = case.node(read(path / "spec.json")["question"])["node_id"]
                    resumed = [s for s in case.state["slices"] if s["node_id"] == node_id and s["round"] == 2]
                    self.assertEqual(len(resumed), 1)
                self.finish(driver)
                if orphaned:
                    for document in [case.cycle / "tree.md", case.cycle / "report.md", *case.cycle.rglob("result.md")]:
                        self.assertNotIn(sid, document.read_text())

    def test_5a12_concurrent_resume(self):
        for condition, point in [("T-resume", "advance.prepared"), ("T-resume", "advance.enqueued"),
                                 ("T-retry", "advance.files_prepared")]:
            with self.subTest(condition=condition, point=point), TemporaryDirectory() as tmp:
                case = reference_case(tmp)
                driver = Driver(case)
                self.assertTrue(driver.finish((condition, point), halt=True))
                if condition == "T-retry":
                    sid, = orphans(case)
                    retry = read(case.cycle / "slices" / sid / "submission.json")
                    previous, = [s for s in case.state["slices"] if s["slice_id"] == retry["source_slice_id"]]
                    self.assertEqual(previous["status"], "failed")
                    key = (previous["node_id"], previous["round"], previous["attempt"] + 1)
                else:
                    entry, = [s for s in case.state["slices"] if s["status"] == "prepared"]
                    key = (entry["node_id"], entry["round"], entry["attempt"])
                with ThreadPoolExecutor(2) as pool:
                    jobs = [pool.submit(driver.run, "--max-steps", "3") for _ in range(2)]
                    for job in jobs:
                        done = job.result()
                        self.assertIn(done.returncode, (0, 2), done.stderr)
                self.finish(driver)
                keys = [(s["node_id"], s["round"], s["attempt"]) for s in case.state["slices"]]
                self.assertEqual(keys.count(key), 1)

    def test_checker_rejects_corrupt_records(self):
        case = self.baseline
        task = Task(case.root, case.directory)
        calls = case.root / "calls.jsonl"
        state = case.cycle / "state.json"
        resumed = next(s for s in task.state["slices"] if s["round"] == 2)
        root = task.state["nodes"][case.task]
        result = case.directory / root["result_path"]
        changes = [
            ("INV-1", calls, lambda: calls.write_text(calls.read_text() + json.dumps(
                next(c for c in task.calls if c["result"] == "stored")) + "\n")),
            ("INV-2", state, lambda: put(state, {**task.state, "slices": [*task.state["slices"], resumed]})),
            ("INV-3", state, lambda: put(state, {**task.state, "nodes": {k: v for k, v in
                task.state["nodes"].items() if k != root["children"][0]}})),
            ("INV-3", result, result.unlink),
        ]
        for expected, path, corrupt in changes:
            with self.subTest(expected=expected, path=path):
                original = path.read_bytes()
                try:
                    corrupt()
                    errors = violations(case.root, case.directory)
                    self.assertTrue(any(e.startswith(expected) for e in errors), errors)
                finally:
                    path.write_bytes(original)
