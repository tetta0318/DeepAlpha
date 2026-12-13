"""7C-01 / 7C-02: pure weighted choice by priority class."""

from collections import Counter
from unittest import TestCase

from deepalpha.workflow.allocation import choose, new_position

A, B, C, D, E = (f"00000000-0000-4000-8000-00000000000{n}" for n in range(1, 6))


def run(candidates, count, position=None):
    position = position or new_position()
    picks = []
    for _ in range(count):
        picks.append(choose(position, candidates)[0])
        position = choose(position, candidates)[1]
    return picks, position


class AllocationTest(TestCase):
    def test_7C_01_fourteen_opportunities_split_8_4_2(self):
        picks, _ = run([(A, "high"), (B, "normal"), (C, "low")], 14)
        self.assertEqual(Counter(picks), {A: 8, B: 4, C: 2})

    def test_7C_01_two_in_a_class_alternate_in_id_order(self):
        picks, _ = run([(B, "high"), (A, "high")], 6)
        self.assertEqual(picks, [A, B, A, B, A, B])

    def test_7C_01_low_only_gets_all_seven(self):
        picks, _ = run([(C, "low")], 7)
        self.assertEqual(picks, [C] * 7)

    def test_7C_01_ring_order_with_all_classes(self):
        picks, _ = run([(A, "high"), (B, "normal"), (C, "low")], 7)
        self.assertEqual(picks, [A, B, A, C, A, B, A])

    def test_7C_01_unknown_class_and_duplicates_rejected(self):
        with self.assertRaises(ValueError):
            choose(new_position(), [(A, "urgent")])
        with self.assertRaises(ValueError):
            choose(new_position(), [(A, "high"), (A, "low")])

    def test_7C_02_empty_candidates_leave_position_unchanged(self):
        _, position = run([(A, "high")], 3)
        before = {"position": position["position"], "last": dict(position["last"])}
        self.assertIsNone(choose(position, []))
        self.assertEqual(position, before)

    def test_7C_02_saved_position_resumes_like_uninterrupted(self):
        cands = [(A, "high"), (B, "high"), (C, "normal"), (D, "low")]
        whole, _ = run(cands, 10)
        head, saved = run(cands, 4)
        tail, _ = run(cands, 6, {"position": saved["position"], "last": dict(saved["last"])})
        self.assertEqual(head + tail, whole)

    def test_7C_02_candidates_appearing_and_vanishing(self):
        position = new_position()
        task, position = choose(position, [(B, "high")])
        self.assertEqual(task, B)
        # A appears; B was the last high choice, so the next larger ID is none and it wraps to A
        task, position = choose(position, [(A, "high"), (B, "high")])
        self.assertEqual(task, A)
        # B vanished; only a normal one remains, scan skips empty classes
        task, position = choose(position, [(E, "normal")])
        self.assertEqual(task, E)
        self.assertEqual(position["last"]["high"], A)
        # A returns later and the previous high choice (A) is gone from the set: next larger ID, else wrap
        task, _ = choose({"position": 0, "last": {"high": A, "normal": None, "low": None}},
                         [(C, "high"), (D, "high")])
        self.assertEqual(task, C)
        task, _ = choose({"position": 0, "last": {"high": E, "normal": None, "low": None}},
                         [(C, "high"), (D, "high")])
        self.assertEqual(task, C)
