"""Check tree CLI registration prerequisites and index-only recovery."""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from support import Scenario


class TreeCliTests(TestCase):
    def test_registered_thought_required(self):
        with TemporaryDirectory() as tmp:
            case = Scenario(Path(tmp))
            self.assertEqual(case.advance(check=False).returncode, 1)
            case.submit("research")
            self.assertEqual(case.advance(check=False).returncode, 1)
            self.assertFalse((case.cycle / "tree.md").exists())

    def test_tree_rebuilds_without_advancing(self):
        with TemporaryDirectory() as tmp:
            case = Scenario(Path(tmp))
            case.submit()
            result = json.loads(case.advance().stdout)
            self.assertEqual(result, {"status": "running", "node_count": 1, "registered_slices": []})
            path = case.cycle / "tree.md"
            original = path.read_bytes()
            path.unlink()
            before = case.state
            result = json.loads(case.cli("tree", case.task).stdout)
            self.assertEqual(result, {"status": "running", "tree_path": str(path)})
            self.assertEqual(case.state, before)
            self.assertEqual(path.read_bytes(), original)
