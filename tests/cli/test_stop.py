"""stop and drain through real processes (7C-05, 7C-06): the stop point, a running round, a held reservation."""

import fcntl
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import FAKE
from support.fleet import Fleet

STOPPED = 86


class StopCli(Fleet):
    def register_first(self):
        self.assertEqual(self.cli(*self.dispatch_args()).returncode, 0)
        return self.read(self.first, "cycles/1/submission.json")

    def test_7c05_stop_recorded_point_then_every_entry_meets_the_record_first(self):
        saved = self.register_first()
        self.assertEqual(self.cli("stop", self.first, stop_at="stop.recorded").returncode, STOPPED)
        record = (self.directory(self.first) / "stop.json").read_bytes()  # published, ops.json not yet reflecting it
        self.assertNotEqual(self.read(self.first, "ops.json")["status"] if (self.directory(self.first) / "ops.json").exists() else None, "stopped")
        run = self.cli("run", self.first, "--gleaner-command", FAKE)
        self.assertEqual((run.returncode, json.loads(run.stdout)["status"]), (0, "stopped"))
        for name in ("advance", "collect"):
            blocked = self.cli(name, self.first, "--gleaner-command", FAKE)
            self.assertEqual(blocked.returncode, 1)
            self.assertIn("reason=task_stopped", blocked.stderr)
        self.assertEqual(self.cli("review", self.first).returncode, 1)
        dispatched = json.loads(self.cli(*self.dispatch_args()).stdout)
        self.assertEqual([e["reason"] for e in dispatched["excluded"]], ["stopped"])
        again = self.cli("stop", self.first)
        self.assertEqual(again.returncode, 0)
        self.assertEqual(json.loads(again.stdout), json.loads(record))
        self.assertEqual((self.directory(self.first) / "stop.json").read_bytes(), record)
        self.assertEqual(self.read(self.first, "ops.json")["status"], "stopped")
        self.assertEqual(self.keys(), [saved["idempotency_key"]])
        shown = json.loads(self.cli("show", self.first).stdout)
        self.assertEqual((shown["ops_status"], shown["reason"]), ("stopped", "user_stopped"))
        self.assertEqual(self.cli("tree", self.first).returncode, 0)

    def test_7c05_stop_waits_for_a_round_in_progress_and_then_wins(self):
        self.register_first()
        lock = (self.directory(self.first) / "cycles/1/.submit.lock").open("a")
        fcntl.flock(lock, fcntl.LOCK_EX)  # a started round holds the cycle lock
        process = self.spawn("stop", self.first)
        time.sleep(1.0)
        self.assertIsNone(process.poll())
        self.assertFalse((self.directory(self.first) / "stop.json").exists())
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
        out, _ = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0)
        self.assertEqual(json.loads(out)["cycle"], 1)
        self.assertTrue((self.directory(self.first) / "stop.json").exists())

    def test_7c05_stop_wins_over_a_reservation_held_by_a_stopped_dispatch(self):
        self.assertEqual(self.cli(*self.dispatch_args(), stop_at="dispatch.reserved").returncode, STOPPED)
        before = self.dispatch_record()
        self.assertIsNotNone(before["reservation"])
        self.assertEqual(self.cli("stop", self.first).returncode, 0)
        result = json.loads(self.cli(*self.dispatch_args()).stdout)
        self.assertEqual((result["status"], result["opportunities"], self.keys()), ("idle", [], []))
        after = self.dispatch_record()
        self.assertIsNone(after["reservation"])
        self.assertEqual((after["position"], after["last"]), (before["position"], before["last"]))

    def test_7c06_drain_needs_a_stop_and_keeps_known_results_when_the_query_fails(self):
        self.register_first()
        refused = self.cli("drain", self.first, "--gleaner-command", FAKE)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("reason=task_not_stopped", refused.stderr)
        self.assertEqual(self.cli("stop", self.first).returncode, 0)
        first = self.cli("drain", self.first, "--gleaner-command", FAKE)
        self.assertEqual(first.returncode, 0, first.stderr)
        known = json.loads(first.stdout)
        self.assertEqual([r["state"] for r in known["outstanding"]], ["queued"])
        self.faults({"command": "status", "kind": "fail"})
        failed = self.cli("drain", self.first, "--gleaner-command", FAKE)
        self.assertEqual(failed.returncode, 1)
        self.assertEqual(self.read(self.first, "drain.json")["outstanding"], known["outstanding"])
        self.assertEqual(len(self.keys()), 1)
