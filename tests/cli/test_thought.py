"""Exercise the thought root round trip (submit --kind thought, collect) through the CLI."""

import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from deepalpha.workflow import collect_task
from deepalpha.workspace import InitialSubmission

FIXTURES = Path(__file__).resolve().parents[2] / "docs" / "fixtures"
FIXTURE_TASK = "11111111-1111-4111-8111-111111111111"
FIXTURE_SLICE = "22222222-2222-4222-8222-222222222222"
SOURCE = FIXTURES / "general-research-source.md"

FAKE_GLEANER = """#!/usr/bin/env python3
import json
from pathlib import Path
import sys

config, command = Path(sys.argv[2]), sys.argv[4]
if sys.argv[1] != "--config" or sys.argv[3] != "--json":
    raise SystemExit(2)
if command == "status":
    print(config.with_name("status.json").read_text())
    raise SystemExit(0)
request = json.loads(Path(sys.argv[5]).read_text())
queue = config.with_name("queue.json")
duplicate = queue.exists()
if duplicate and request != json.loads(queue.read_text()):
    raise SystemExit(4)
queue.write_text(json.dumps(request))
print(json.dumps({
    "schema": 1, "ok": True, "command": "enqueue", "duplicate": duplicate,
    "project_id": request["project_id"], "task_id": "a" * 32,
    "workload": "document-synthesis v1",
}))
"""


class ThoughtTests(TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        (self.root / "workspace").mkdir()
        (self.root / "artifacts").mkdir()
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"paths": {
            "workspace_roots": {"document-synthesis": "workspace"}, "artifact_root": "artifacts",
        }}), encoding="utf-8")
        self.fake = self.root / "gleaner"
        self.fake.write_text(FAKE_GLEANER, encoding="utf-8")
        self.fake.chmod(0o700)
        self.data = self.root / "data"
        self.gleaner_id = "a" * 32

    def cli(self, *args):
        source = Path(__file__).resolve().parents[2] / "src"
        return subprocess.run(
            [sys.executable, "-m", "deepalpha", "--data-dir", str(self.data), *args],
            cwd=self.root, env={**os.environ, "PYTHONPATH": str(source)},
            capture_output=True, text=True,
        )

    def create(self, *attach):
        created = self.cli("create", "夜間開館案の利点と負担を整理する。", *[
            part for path in attach for part in ("--attach", str(path))])
        self.assertEqual(created.returncode, 0, created.stderr)
        self.task_id = created.stdout.strip()
        self.cycle = self.data / "tasks" / self.task_id / "cycles" / "1"

    def submit(self, *extra):
        return self.cli(
            "submit", self.task_id, "--gleaner-config", str(self.config), "--project-id", "test",
            "--gleaner-command", str(self.fake), *extra)

    def collect(self):
        return self.cli("collect", self.task_id, "--gleaner-command", str(self.fake))

    def slice_file(self, name):
        return self.cycle / "slices" / self.slice_id / name

    def submit_thought(self):
        self.create(SOURCE)
        response = self.submit("--kind", "thought")
        self.assertEqual(response.returncode, 0, response.stderr)
        self.response = json.loads(response.stdout)
        self.slice_id = self.response["slice_id"]
        return self.response

    def status(self, state="succeeded", revision=1):
        (self.root / "status.json").write_text(json.dumps({
            "schema": 1, "command": "status", "ok": True, "tasks": {"list": [{
                "task_id": self.gleaner_id, "project_id": "test",
                "workload": "document-synthesis v1", "state": state,
                "checkpoint_revision": revision, "reason": None, "block": None,
            }]},
        }), encoding="utf-8")

    def write_artifact(self, decision_text):
        """Write a Gleaner result for the saved submission and mark the task succeeded."""
        payload = json.loads((self.root / "queue.json").read_text())["payload"]
        result = {
            "artifact_version": 1, "task_id": self.gleaner_id, "goal": payload["goal"],
            "summary": "Thought summary.",
            "fields": {"summary": "Thought summary.", "decision_json": decision_text},
            "source_references": [payload["sources"][-1]],
        }
        path = self.root / "artifacts" / self.gleaner_id / "result.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(result), encoding="utf-8")
        self.status()
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def decision(self, name="spawn"):
        text = (FIXTURES / f"thought-decision-{name}.json").read_text(encoding="utf-8")
        return text.replace(FIXTURE_TASK, self.task_id).replace(FIXTURE_SLICE, self.slice_id)

    def test_submit_registers_thought_root(self):  # 3A-11
        response = self.submit_thought()
        self.assertEqual(response["kind"], "thought")
        self.assertEqual(response["cycle"], 1)
        queued = json.loads((self.root / "queue.json").read_text())
        payload = queued["payload"]
        self.assertEqual(payload["required_fields"], ["summary", "decision_json", "source_references"])
        self.assertEqual(queued["slices"], ["whole-section"])
        brief = (self.root / "workspace" / payload["sources"][0]).read_bytes()
        self.assertEqual(brief, self.slice_file("brief.md").read_bytes())
        staged = self.root / "workspace" / payload["sources"][1]
        self.assertEqual(staged.read_bytes(), SOURCE.read_bytes())
        spec = json.loads(self.slice_file("spec.json").read_text())
        self.assertEqual(spec["kind"], "thought")
        state = json.loads((self.cycle / "state.json").read_text())
        self.assertEqual([entry["kind"] for entry in state["slices"]], ["thought"])
        self.assertEqual(json.loads((self.cycle / "submission.json").read_text())["kind"], "thought")

    def test_attachmentless_thought_and_research(self):  # 3A-11
        self.create()
        self.assertEqual(self.submit().returncode, 1)
        response = self.submit("--kind", "thought")
        self.assertEqual(response.returncode, 0, response.stderr)
        self.assertEqual(json.loads(response.stdout)["kind"], "thought")

    def test_resubmit_and_tampering(self):  # 3A-12
        first = self.submit_thought()
        again = json.loads(self.submit("--kind", "thought").stdout)
        self.assertEqual((again["slice_id"], again["idempotency_key"]),
                         (first["slice_id"], first["idempotency_key"]))
        self.assertTrue(again["duplicate"])
        before = (self.cycle / "submission.json").read_bytes()
        self.assertEqual(self.submit("--kind", "research").returncode, 1)
        for name in ("brief.md", "spec.json"):
            path = self.slice_file(name)
            original = path.read_bytes()
            path.write_bytes(original + b" ")
            rerun = self.submit("--kind", "thought")
            self.assertEqual(rerun.returncode, 1, name)
            path.write_bytes(original)
        self.assertEqual((self.cycle / "submission.json").read_bytes(), before)

    def test_collect_accepts_decision(self):  # 3A-13
        self.submit_thought()
        digest = self.write_artifact(self.decision())
        response = self.collect()
        self.assertEqual(response.returncode, 0, response.stderr)
        collected = json.loads(response.stdout)
        self.assertEqual(collected["kind"], "thought")
        self.assertEqual(collected["status"], "completed")
        self.assertNotIn("result", collected)
        self.assertEqual(collected["artifact"]["sha256"], digest)
        self.assertEqual(collected["summary"], "Thought summary.")
        self.assertTrue(all(set(item) == {"source", "input"} for item in collected["sources"]))
        decision = collected["decision"]
        self.assertEqual(decision["action"], "spawn")
        directory = f"cycles/1/slices/{self.slice_id}"
        self.assertEqual(decision["record"], f"{directory}/decision.md")
        self.assertEqual(decision["next"], f"{directory}/next.json")
        for name in ("decision.json", "decision.md", "next.json"):
            self.assertTrue(self.slice_file(name).is_file(), name)
        self.assertEqual(json.loads((self.cycle / "collection.json").read_text()), collected)
        nxt = json.loads(self.slice_file("next.json").read_text())
        self.assertEqual(nxt["artifact_sha256"], digest)
        ids = [child["slice_id"] for child in decision["children"]]
        self.assertEqual(ids, [child["slice_id"] for child in nxt["children"]])
        self.assertTrue(ids)
        again = json.loads(self.collect().stdout)
        self.assertEqual(again, collected)

    def test_collect_rejects_invalid_decision(self):  # 3A-14
        self.submit_thought()
        self.write_artifact("```json\n" + self.decision() + "\n```")
        response = self.collect()
        self.assertEqual(response.returncode, 1)
        self.assertIn("decision_not_json", response.stderr)
        collection = json.loads((self.cycle / "collection.json").read_text())
        self.assertEqual(collection["status"], "rejected")
        self.assertEqual(collection["decision_error"]["code"], "decision_not_json")
        rejection = json.loads(self.slice_file("rejection.json").read_text())
        self.assertEqual(rejection["code"], "decision_not_json")
        for name in ("decision.json", "decision.md", "next.json"):
            self.assertFalse(self.slice_file(name).exists(), name)
        saved = (self.slice_file("rejection.json").read_bytes(), (self.cycle / "collection.json").read_bytes())
        again = self.collect()
        self.assertEqual(again.returncode, 1)
        self.assertEqual(again.stderr, response.stderr)

        self.write_artifact(self.decision())  # a different artifact must not replace the pinned one
        changed = self.collect()
        self.assertEqual(changed.returncode, 1)
        self.assertEqual(
            (self.slice_file("rejection.json").read_bytes(), (self.cycle / "collection.json").read_bytes()), saved)
        self.assertFalse(self.slice_file("decision.json").exists())

    def test_out_of_range_reference_is_rejected(self):  # 3A-14
        self.submit_thought()
        decision = json.loads(self.decision("answer"))
        decision["evidence"][0]["source"] = "deepalpha/other/1/x/attachments/1/missing.md"
        self.write_artifact(json.dumps(decision))
        response = self.collect()
        self.assertEqual(response.returncode, 1)
        self.assertIn("decision_reference_out_of_scope", response.stderr)
        self.assertEqual(json.loads(self.slice_file("rejection.json").read_text())["code"],
                         "decision_reference_out_of_scope")

    def test_changed_artifact_after_acceptance_keeps_records(self):  # 3A-14
        self.submit_thought()
        self.write_artifact(self.decision("answer"))
        self.assertEqual(self.collect().returncode, 0)
        saved = {name: self.slice_file(name).read_bytes() for name in ("decision.json", "decision.md", "next.json")}
        collection = (self.cycle / "collection.json").read_bytes()
        self.write_artifact(self.decision("stop"))
        self.assertEqual(self.collect().returncode, 1)
        self.assertEqual({name: self.slice_file(name).read_bytes() for name in saved}, saved)
        self.assertEqual((self.cycle / "collection.json").read_bytes(), collection)

    def test_interrupted_before_collection_commit_reuses_child_ids(self):  # 3A-15
        self.submit_thought()
        self.write_artifact(self.decision())
        with patch.object(InitialSubmission, "save_collection", side_effect=OSError("interrupted")):
            with self.assertRaises(OSError):
                collect_task(self.data, self.task_id, command=str(self.fake))
        self.assertTrue(self.slice_file("next.json").is_file())
        self.assertFalse((self.cycle / "collection.json").exists())
        planned = [child["slice_id"] for child in json.loads(self.slice_file("next.json").read_text())["children"]]
        response = self.collect()
        self.assertEqual(response.returncode, 0, response.stderr)
        collected = json.loads(response.stdout)
        self.assertEqual([child["slice_id"] for child in collected["decision"]["children"]], planned)
        self.assertEqual(json.loads((self.cycle / "collection.json").read_text()), collected)

    def test_non_completed_states_match_research(self):  # 3A-16
        self.submit_thought()
        for state, revision, category in [
            ("queued", 0, "waiting"), ("active", 1, "partial"), ("failed", 1, "failed"),
        ]:
            with self.subTest(state=state):
                self.status(state, revision)
                response = self.collect()
                self.assertEqual(response.returncode, 0, response.stderr)
                collected = json.loads(response.stdout)
                self.assertEqual((collected["status"], collected["kind"]), (category, "thought"))
                self.assertNotIn("decision", collected)

    def test_interrupted_before_decision_record_reuses_child_ids(self):  # 3A-15
        self.submit_thought()
        self.write_artifact(self.decision())
        real = InitialSubmission.write_slice_file

        def fail_on_record(workspace, slice_id, name, data, *, immutable):
            if name == "decision.md":
                raise OSError("interrupted")
            real(workspace, slice_id, name, data, immutable=immutable)

        with patch.object(InitialSubmission, "write_slice_file", fail_on_record):
            with self.assertRaises(OSError):
                collect_task(self.data, self.task_id, command=str(self.fake))
        self.assertFalse(self.slice_file("decision.md").exists())
        planned = json.loads(self.slice_file("next.json").read_text())["children"]
        response = self.collect()
        self.assertEqual(response.returncode, 0, response.stderr)
        collected = json.loads(response.stdout)
        self.assertEqual([c["slice_id"] for c in collected["decision"]["children"]],
                         [c["slice_id"] for c in planned])
        self.assertIn(planned[0]["slice_id"], self.slice_file("decision.md").read_text(encoding="utf-8"))
