"""Run the normal submission CLI against a simulated Gleaner enqueue command."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase


FAKE_ENQUEUE = """#!/usr/bin/env python3
import json
from pathlib import Path
import sys

config, command, payload = Path(sys.argv[2]), sys.argv[4], Path(sys.argv[5])
if sys.argv[1:2] != ["--config"] or sys.argv[3] != "--json" or command != "enqueue":
    raise SystemExit(2)
request = json.loads(payload.read_text())
database = config.with_name("queue.json")
duplicate = database.exists()
if duplicate:
    if request != json.loads(database.read_text()):
        raise SystemExit(4)
else:
    database.write_text(json.dumps(request))
    raise SystemExit(1)
mode = config.with_name("mode")
if mode.exists() and mode.read_text() == "malformed":
    print("malformed")
    raise SystemExit(0)
task_id = "b" * 32 if mode.exists() else "a" * 32
print(json.dumps({
    "schema": 1, "ok": True, "command": "enqueue", "duplicate": duplicate,
    "project_id": request["project_id"], "task_id": task_id,
    "workload": "document-synthesis v1",
}))
"""


class SubmitTests(TestCase):
    def run_cli(self, cwd, *args):
        source = Path(__file__).resolve().parents[2] / "src"
        return subprocess.run(
            [sys.executable, "-m", "deepalpha", "--data-dir", "data", *args],
            cwd=cwd, env={**os.environ, "PYTHONPATH": str(source)},
            capture_output=True, text=True,
        )

    def test_lost_response_retry_and_id_mismatch(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            workspace = root / "workspace"
            workspace.mkdir()
            config = root / "config.json"
            config.write_text(json.dumps({
                "paths": {"workspace_roots": {"document-synthesis": "workspace"}},
            }), encoding="utf-8")
            fake = root / "gleaner"
            fake.write_text(FAKE_ENQUEUE, encoding="utf-8")
            fake.chmod(0o700)
            (root / "source.md").write_text("Source text", encoding="utf-8")
            created = self.run_cli(root, "create", "Research question", "--attach", "source.md")
            self.assertEqual(created.returncode, 0, created.stderr)
            task_id = created.stdout.strip()
            args = (
                "submit", task_id, "--gleaner-config", str(config),
                "--project-id", "test", "--gleaner-command", str(fake),
            )
            cycle = root / "data" / "tasks" / task_id / "cycles" / "1"
            first = self.run_cli(root, *args)
            self.assertEqual(first.returncode, 1)
            self.assertEqual(first.stdout, "")
            saved = json.loads((cycle / "submission.json").read_text())
            self.assertIsNone(saved["gleaner_task_id"])
            submission = json.loads((root / "queue.json").read_text())
            self.assertEqual(submission, saved["submission"])
            reference = submission["payload"]["sources"][0]
            self.assertEqual((workspace / reference).read_text(), "Source text")

            retry = self.run_cli(root, *args)
            self.assertEqual(retry.returncode, 0, retry.stderr)
            response = json.loads(retry.stdout)
            self.assertTrue(response["duplicate"])
            self.assertEqual(response["slice_id"], saved["slice_id"])
            self.assertEqual(response["gleaner_task_id"], "a" * 32)
            state = json.loads((cycle / "state.json").read_text())
            self.assertEqual(state["slices"][0]["gleaner_task_id"], "a" * 32)
            self.assertEqual(len(state["slices"]), 1)

            mode = root / "mode"
            for value in ("mismatch", "malformed"):
                mode.write_text(value, encoding="utf-8")
                failure = self.run_cli(root, *args)
                self.assertEqual(failure.returncode, 1)
                self.assertEqual(failure.stdout, "")
                self.assertTrue(failure.stderr)
                current = json.loads((cycle / "submission.json").read_text())
                self.assertEqual(current["gleaner_task_id"], "a" * 32)

            mode.unlink()
            (workspace / reference).write_text("Changed", encoding="utf-8")
            failure = self.run_cli(root, *args)
            self.assertEqual(failure.returncode, 1)
            self.assertIn("Staged source has changed", failure.stderr)
