"""Exercise the collect CLI and its last-verified-result boundary."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import uuid4

from deepalpha.workflow import create_task


FAKE_STATUS = """#!/usr/bin/env python3
import sys
from pathlib import Path

if sys.argv[1] != "--config" or sys.argv[3:] != ["--json", "status", "--all"]:
    raise SystemExit(2)
print(Path(sys.argv[2]).with_name("status.json").read_text())
"""


class CollectTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.data = self.root / "data"
        self.artifacts = self.root / "artifacts"
        self.config = self.root / "config.json"
        self.config.write_text('{"paths":{"artifact_root":"artifacts"}}', encoding="utf-8")
        self.fake = self.root / "gleaner"
        self.fake.write_text(FAKE_STATUS, encoding="utf-8")
        self.fake.chmod(0o700)
        attachment = self.root / "source.md"
        attachment.write_text("Source", encoding="utf-8")
        self.task_id = create_task(self.data, "Question", attachments=[attachment])
        self.slice_id = str(uuid4())
        self.gleaner_id = "a" * 32
        self.cycle = self.data / "tasks" / self.task_id / "cycles" / "1"
        self.attachment = "attachments/1/source.md"
        self.staged = f"deepalpha/{self.task_id}/1/{self.slice_id}/{self.attachment}"
        self.submission = self.cycle / "submission.json"
        self.submission.write_text(json.dumps({
            "slice_id": self.slice_id,
            "gleaner_task_id": self.gleaner_id,
            "gleaner_config": str(self.config),
            "gleaner_config_sha256": hashlib.sha256(self.config.read_bytes()).hexdigest(),
            "submission": {
                "project_id": "test",
                "payload": {
                    "goal": "Question", "sources": [self.staged],
                    "required_fields": ["summary", "source_references"],
                },
            },
        }), encoding="utf-8")
        self.collection = self.cycle / "collection.json"
        self.artifact = self.artifacts / self.gleaner_id / "result.json"
        self.artifact.parent.mkdir(parents=True)
        self.result = {
            "artifact_version": 1,
            "task_id": self.gleaner_id,
            "goal": "Question",
            "summary": "Synthesized outcome.",
            "fields": {"summary": "Summary text."},
            "source_references": [self.staged],
        }

    def status(self, **overrides):
        state = {
            "task_id": self.gleaner_id, "project_id": "test",
            "workload": "document-synthesis v1", "state": "queued",
            "checkpoint_revision": 0, "reason": None, "block": None,
            **overrides,
        }
        (self.root / "status.json").write_text(json.dumps({
            "schema": 1, "command": "status", "ok": True, "tasks": {"list": [state]},
        }), encoding="utf-8")

    def collect(self):
        source = Path(__file__).resolve().parents[2] / "src"
        return subprocess.run(
            [sys.executable, "-m", "deepalpha", "--data-dir", str(self.data),
             "collect", self.task_id, "--gleaner-command", str(self.fake)],
            cwd=self.root, env={**os.environ, "PYTHONPATH": str(source)},
            capture_output=True, text=True,
        )

    def test_waiting_partial_and_failed(self):
        for state, revision, category, reason in [
            ("queued", 0, "waiting", None),
            ("active", 1, "partial", "attempt_opened"),
            ("blocked", 0, "waiting", "prerequisite_failed"),
            ("cancelled", 1, "failed", "operator_cancelled"),
        ]:
            with self.subTest(state=state):
                self.status(state=state, checkpoint_revision=revision, reason=reason)
                response = self.collect()
                self.assertEqual(response.returncode, 0, response.stderr)
                collected = json.loads(response.stdout)
                self.assertEqual(collected["status"], category)
                self.assertEqual(collected["gleaner_state"], state)
                self.assertEqual(collected["checkpoint_revision"], revision)
                self.assertEqual(collected["reason"], reason)
                self.assertEqual(json.loads(self.collection.read_text()), collected)

    def test_completed_result_and_failures_preserve_last_collection(self):
        self.status(state="succeeded", checkpoint_revision=1)
        self.artifact.write_text(json.dumps(self.result), encoding="utf-8")
        response = self.collect()
        self.assertEqual(response.returncode, 0, response.stderr)
        collected = json.loads(response.stdout)
        self.assertEqual(collected["status"], "completed")
        self.assertEqual(collected["result"], self.result)
        self.assertEqual(collected["sources"], [{"source": self.staged, "attachment": self.attachment}])
        self.assertEqual(collected["artifact"], {
            "path": f"{self.gleaner_id}/result.json",
            "sha256": hashlib.sha256(self.artifact.read_bytes()).hexdigest(),
        })
        verified = self.collection.read_bytes()
        self.assertEqual(json.loads(self.collect().stdout), collected)

        for wrong in [
            {"task_id": "b" * 32}, {"fields": {}}, {"source_references": ["unsubmitted.md"]},
        ]:
            with self.subTest(wrong=wrong):
                self.artifact.write_text(json.dumps({**self.result, **wrong}), encoding="utf-8")
                self.assert_failed_collection(verified)
        self.artifact.unlink()
        self.assert_failed_collection(verified)
        outside = self.root / "outside.json"
        outside.write_text(json.dumps(self.result), encoding="utf-8")
        self.artifact.symlink_to(outside)
        self.assert_failed_collection(verified)
        self.status(task_id="c" * 32)
        self.assert_failed_collection(verified)
        self.config.write_text("{}", encoding="utf-8")
        self.assert_failed_collection(verified)

    def assert_failed_collection(self, verified):
        failed = self.collect()
        self.assertEqual(failed.returncode, 1, failed.stderr)
        self.assertEqual(failed.stdout, "")
        self.assertTrue(failed.stderr)
        self.assertEqual(self.collection.read_bytes(), verified)
