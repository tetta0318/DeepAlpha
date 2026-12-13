"""Check per-cycle storage (7A-01): cycle 2 next to untouched cycle 1, input references and past indexes."""

import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import uuid4

from deepalpha.workflow import create_task
from deepalpha.workspace import (
    InitialSubmission, InvalidTaskRecord, load_state, lock_initial_submission, lock_tree, regenerate_index,
    save_state, task_directory, write_report, write_result,
)
from test_tree import FACTS, ROOT, make_state, populate


def snapshot(root: Path) -> dict[str, str]:
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and p.name != ".submit.lock"}


def cycle2_state():
    text = json.dumps(make_state()).replace("cycles/1/", "cycles/2/")
    return {**json.loads(text), "cycle": 2}


class CycleStorageTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data_dir = Path(tmp.name)
        self.task_id = create_task(self.data_dir, "Request")
        self.directory = task_directory(self.data_dir, self.task_id)
        populate(self.directory)
        regenerate_index(self.directory, load_state(self.directory, 1))
        write_report(self.directory, "report one\n")

    def test_cycle_two_leaves_cycle_one_untouched(self):
        before = snapshot(self.directory / "cycles/1")
        state = cycle2_state()
        (self.directory / "cycles/2").mkdir()
        with lock_tree(self.directory, 2):
            save_state(self.directory, state)
            for node_id, node in state["nodes"].items():
                write_result(self.directory, node, FACTS[node_id])
            self.assertEqual(load_state(self.directory, 2), state)
        slice_id = str(uuid4())
        with lock_initial_submission(self.data_dir, self.task_id, 2) as workspace:
            self.assertEqual(workspace.cycle, self.directory / "cycles/2")
            workspace.slice_id = slice_id
            workspace.write_slice_file(slice_id, "brief.md", "brief", immutable=True)
            self.assertEqual(workspace.slice_file(slice_id, "brief.md"),
                             self.directory / "cycles/2/slices" / slice_id / "brief.md")
            workspace.fetch_file(slice_id, "result.md")
        self.assertEqual(write_report(self.directory, "report two\n", cycle=2),
                         hashlib.sha256(b"report two\n").hexdigest())
        self.assertEqual((self.directory / "cycles/2/report.md").read_text(), "report two\n")
        self.assertEqual(write_report(self.directory, "report one\n"), hashlib.sha256(b"report one\n").hexdigest())
        self.assertEqual(snapshot(self.directory / "cycles/1"), before)

    def test_input_references_stay_inside_the_cycle(self):
        sid = str(uuid4())
        two = InitialSubmission(self.directory, cycle=2)
        one = InitialSubmission(self.directory)
        ok = f"cycles/2/slices/{sid}/decision.md"
        self.assertEqual(two.input_file(ok), self.directory / ok)
        self.assertEqual(two.input_file(f"cycles/2/fetches/{sid}/result.md"),
                         self.directory / f"cycles/2/fetches/{sid}/result.md")
        for relative in (f"cycles/1/slices/{sid}/decision.md", f"cycles/1/fetches/{sid}/result.md",
                         f"cycles/2/slices/../../1/slices/{sid}/decision.md", f"cycles/02/slices/{sid}/decision.md"):
            with self.subTest(relative=relative), self.assertRaises(InvalidTaskRecord):
                two.input_file(relative)
        with self.assertRaises(InvalidTaskRecord):
            one.input_file(ok)

    def test_symlink_input_is_refused(self):
        sid = str(uuid4())
        outside = self.directory / "cycles/1/slices" / ROOT
        link = self.directory / "cycles/2/slices" / sid
        link.parent.mkdir(parents=True)
        link.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(InvalidTaskRecord):
            InitialSubmission(self.directory, cycle=2).input_file(f"cycles/2/slices/{sid}/decision.md")

    def test_past_index_keeps_context_target(self):
        context = (self.directory / "context.md").read_bytes()
        state = cycle2_state()
        (self.directory / "cycles/2").mkdir()
        save_state(self.directory, state)
        for node_id, node in state["nodes"].items():
            write_result(self.directory, node, FACTS[node_id])
        regenerate_index(self.directory, state, update_context=False)
        self.assertTrue((self.directory / "cycles/2/tree.md").exists())
        self.assertEqual((self.directory / "context.md").read_bytes(), context)
        regenerate_index(self.directory, state)
        self.assertIn(b"cycles/2/tree.md", (self.directory / "context.md").read_bytes())

    def test_invalid_cycle_numbers(self):
        for cycle in (0, -1, True, "1", 1.0):
            with self.subTest(cycle=cycle), self.assertRaises(InvalidTaskRecord):
                InitialSubmission(self.directory, cycle=cycle)
