"""7C-01 / 7C-02: shared dispatch record, reservation and recovery."""

import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

from deepalpha.workflow.allocation import choose
from deepalpha.workspace.dispatch import load_dispatch, lock_dispatch, release, reserve, settle
from deepalpha.workspace.errors import InvalidTaskRecord

A, B, C = (f"00000000-0000-4000-8000-00000000000{n}" for n in range(1, 4))
CANDS = [(A, "high"), (B, "normal"), (C, "low")]
SRC = str(Path(__file__).resolve().parents[2] / "src")

CHILD = """
import os, sys
from pathlib import Path
from deepalpha.workflow.allocation import choose
from deepalpha.workspace.dispatch import lock_dispatch, reserve, settle
d = Path(sys.argv[1]); mode = sys.argv[2]
cands = [("%s", "high"), ("%s", "normal"), ("%s", "low")]
with lock_dispatch(d):
    r = reserve(d, lambda rec: choose(rec, cands), lambda t: (1, "key-" + t[-1]))
    if mode == "die":
        os._exit(7)
    settle(d)
print(r["task_id"])
""" % (A, B, C)


def child(directory, mode):
    env = {**os.environ, "PYTHONPATH": SRC}
    return subprocess.Popen([sys.executable, "-c", CHILD, str(directory), mode], env=env,
                            stdout=subprocess.PIPE, text=True)


def step(directory, cands=CANDS):
    with lock_dispatch(directory):
        held = reserve(directory, lambda rec: choose(rec, cands), lambda t: (1, "key-" + t[-1]))
        if held is not None:
            settle(directory)
        return held and held["task_id"]


class DispatchTest(TestCase):
    def setUp(self):
        self._tmp = TemporaryDirectory()
        self.dir = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

    def test_7C_01_fourteen_saved_choices_split_8_4_2(self):
        picks = [step(self.dir) for _ in range(14)]
        self.assertEqual((picks.count(A), picks.count(B), picks.count(C)), (8, 4, 2))

    def test_7C_02_idle_writes_nothing(self):
        self.assertIsNone(step(self.dir, []))
        self.assertFalse((self.dir / "dispatch.json").exists())
        step(self.dir)
        before = (self.dir / "dispatch.json").read_text()
        self.assertIsNone(step(self.dir, []))
        self.assertEqual((self.dir / "dispatch.json").read_text(), before)

    def test_7C_02_reservation_returned_again_until_settled(self):
        with lock_dispatch(self.dir):
            first = reserve(self.dir, lambda rec: choose(rec, CANDS), lambda t: (2, "k1"))
            again = reserve(self.dir, lambda rec: choose(rec, [(C, "low")]), lambda t: (9, "other"))
            self.assertEqual(first, again)
            self.assertEqual(load_dispatch(self.dir)["position"], 0)
            settle(self.dir)
            self.assertIsNone(load_dispatch(self.dir)["reservation"])
            self.assertEqual(load_dispatch(self.dir)["position"], 1)

    def test_7C_02_release_clears_without_moving(self):
        with lock_dispatch(self.dir):
            reserve(self.dir, lambda rec: choose(rec, CANDS), lambda t: (1, "k"))
            release(self.dir)
            record = load_dispatch(self.dir)
        self.assertIsNone(record["reservation"])
        self.assertEqual(record["position"], 0)

    def test_7C_02_process_dying_before_settlement_then_same_key(self):
        proc = child(self.dir, "die")
        proc.wait(timeout=60)
        self.assertEqual(proc.returncode, 7)
        held = load_dispatch(self.dir)["reservation"]
        self.assertEqual((held["task_id"], held["key"]), (A, "key-1"))
        survivor = child(self.dir, "ok")
        out, _ = survivor.communicate(timeout=60)
        self.assertEqual((survivor.returncode, out.strip()), (0, A))
        rest = [step(self.dir) for _ in range(6)]
        uninterrupted = TemporaryDirectory()
        self.addCleanup(uninterrupted.cleanup)
        plain = [step(Path(uninterrupted.name)) for _ in range(7)]
        self.assertEqual([A] + rest, plain)

    def test_7C_02_two_concurrent_processes_choose_distinct_steps(self):
        procs = [child(self.dir, "ok") for _ in range(4)]
        outs = [p.communicate(timeout=60)[0].strip() for p in procs]
        self.assertEqual([p.returncode for p in procs], [0] * 4)
        self.assertEqual(sorted(outs), sorted([A, B, A, C]))
        self.assertEqual(load_dispatch(self.dir)["position"], 4)

    def test_7C_02_damaged_records_are_rejected(self):
        step(self.dir)
        good = (self.dir / "dispatch.json").read_text()
        bad = ["", "{", "[]", good.replace('"version": 1', '"version": 2'),
               good.replace('"position": 1', '"position": 9'),
               good.replace('"position": 1', '"position": true'),
               good.replace(A, "not-a-uuid"),
               good.replace('"reservation": null', '"reservation": {"task_id": "' + A + '"}'),
               good.replace(', "reservation": null', ""),
               good.replace('"reservation": null', '"reservation": null, "extra": 1')]
        for text in bad:
            (self.dir / "dispatch.json").write_text(text)
            with self.assertRaises(InvalidTaskRecord, msg=text):
                load_dispatch(self.dir)

    def test_7C_02_candidates_appear_and_vanish_between_choices(self):
        self.assertEqual(step(self.dir, [(B, "high")]), B)
        self.assertEqual(step(self.dir, [(A, "high"), (B, "high")]), A)
        self.assertEqual(step(self.dir, [(C, "low")]), C)
        self.assertEqual(step(self.dir, [(A, "high")]), A)
