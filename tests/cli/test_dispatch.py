"""dispatch through real processes (7C-03, 7C-04): exit codes, races, and stops at the dispatch stop points."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import catalog_bytes
from support.fleet import Fleet

STOPPED = 86


class DispatchCli(Fleet):
    def run_dispatch(self, *extra, stop_at=None):
        return self.cli(*self.dispatch_args(*extra), stop_at=stop_at)

    def test_7c03_idle_exits_zero_and_progress_lists_the_opportunity(self):
        done = self.run_dispatch()
        self.assertEqual(done.returncode, 0, done.stderr)
        first = json.loads(done.stdout)
        self.assertEqual((first["status"], len(first["opportunities"])), ("progress", 1))
        idle = json.loads(self.run_dispatch().stdout)
        self.assertEqual((idle["status"], idle["opportunities"], idle["errors"]), ("idle", [], []))
        self.assertEqual(self.run_dispatch("--turns", "0").returncode, 2)

    def test_7c04_two_racing_dispatches_one_stopped_after_acceptance(self):
        self.create(), self.create()
        stopped = self.spawn(*self.dispatch_args("--turns", "1"), stop_at="submit.enqueued")
        racing = self.spawn(*self.dispatch_args("--turns", "1"))
        out_stopped, out_racing = stopped.communicate(), racing.communicate()
        self.assertEqual((stopped.returncode, racing.returncode), (STOPPED, 0), out_racing[1])
        reported = [o["key"] for o in json.loads(out_racing[0])["opportunities"]]
        while True:  # resume and finish: a held reservation is replayed with its own key
            more = json.loads(self.run_dispatch().stdout)
            if more["status"] == "idle":
                break
            reported += [o["key"] for o in more["opportunities"]]
        self.assertEqual(sorted(reported), sorted(self.keys()))
        self.assertEqual(len(set(reported)), len(reported))
        self.assertEqual(len(reported), 3)
        self.assertIsNone(self.dispatch_record()["reservation"])
        self.assertEqual(sum(1 for c in self.calls() if c["result"] == "stored"), 3)

    def test_7c04_stop_after_dispatch_reserved_replays_the_same_key(self):
        self.create()
        self.assertEqual(self.run_dispatch(stop_at="dispatch.reserved").returncode, STOPPED)
        held = self.dispatch_record()["reservation"]
        self.assertEqual(self.keys(), [])
        resumed = json.loads(self.run_dispatch().stdout)
        self.assertEqual([o["key"] for o in resumed["opportunities"]], [held["key"]])
        self.assertEqual(self.keys(), [held["key"]])
        self.assertIsNone(self.dispatch_record()["reservation"])

    def test_7c04_stop_after_dispatch_settled_spends_one_opportunity_only(self):
        self.create()
        self.assertEqual(self.run_dispatch(stop_at="dispatch.settled").returncode, STOPPED)
        self.assertEqual(len(self.keys()), 1)
        self.assertIsNone(self.dispatch_record()["reservation"])
        second = json.loads(self.run_dispatch().stdout)
        self.assertEqual(len(second["opportunities"]), 1)
        self.assertEqual(len(set(self.keys())), 2)

    def test_7c04_stop_after_acceptance_resumes_without_a_second_key(self):
        self.create()
        self.assertEqual(self.run_dispatch(stop_at="submit.enqueued").returncode, STOPPED)
        held = self.dispatch_record()["reservation"]
        self.assertEqual(self.keys(), [held["key"]])
        resumed = json.loads(self.run_dispatch().stdout)
        self.assertEqual([o["key"] for o in resumed["opportunities"]], [held["key"]])
        self.assertEqual(self.keys(), [held["key"]])  # one spent opportunity, one key

    def test_7c04_permanent_error_exits_one_and_transient_error_does_not(self):
        flaky, damaged = self.create("high"), self.create("low")
        self.faults({"command": "enqueue", "kind": "fail_before_store", "slice": flaky, "times": 1})
        transient = self.run_dispatch()
        self.assertEqual(transient.returncode, 0, transient.stderr)
        self.assertEqual([e["transient"] for e in json.loads(transient.stdout)["errors"]], [True])
        (self.directory(damaged) / "task.json").write_text("{")
        permanent = self.run_dispatch()
        self.assertEqual(permanent.returncode, 1)
        self.assertEqual([e["reason"] for e in json.loads(permanent.stdout)["errors"]], ["invalid_task_record"])

    def test_7c03_sources_apply_to_a_task_not_yet_started_only(self):
        sources = self.case.root / "catalog.json"
        sources.write_bytes(catalog_bytes())
        self.assertEqual(self.run_dispatch("--sources", str(sources)).returncode, 0)
        self.assertEqual(self.read(self.first, "cycles/1/state.json")["single_cycle"]["version"], 2)
        sources.write_bytes(catalog_bytes(user_agent="Other/1.0"))  # a started task is not compared
        again = self.run_dispatch("--sources", str(sources))
        self.assertEqual((again.returncode, json.loads(again.stdout)["errors"]), (0, []), again.stderr)
