"""Drive separate DeepAlpha CLI processes against fixed, local Gleaner artifacts."""

import json
import os
from pathlib import Path
import subprocess
import sys

HERE = Path(__file__).resolve().parent
FAKE = str(HERE / "fake_gleaner.py")


def read(path):
    return json.loads(path.read_text())


def put(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record))


class Scenario:
    def __init__(self, root):
        self.root = root
        self.config = root / "config.json"
        self.staged = root / "staged"
        self.staged.mkdir()
        put(self.config, {"paths": {"workspace_roots": {"document-synthesis": "staged"},
                                    "artifact_root": "artifacts"}})
        self.source = root / "report.md"
        self.source.write_text("根拠" * 10000)
        small = root / "short.md"
        small.write_text("Short attachment")
        self.task = self.cli("create", "Root?", "--attach", str(self.source), "--attach", str(small)).stdout.strip()
        self.directory = root / "data/tasks" / self.task
        self.cycle = self.directory / "cycles/1"

    def cli(self, *args, check=True, stop="", ids=(), stop_at=None):
        env = {**os.environ, "PYTHONPATH": str(HERE.parents[1] / "src"),
               "LOCK_TASK": getattr(self, "task", ""), "STOP_AFTER": stop, "TEST_IDS": json.dumps(ids)}
        if stop_at is None:
            env.pop("DEEPALPHA_STOP_AT", None)
        else:
            env["DEEPALPHA_STOP_AT"] = stop_at
        return subprocess.run(
            [sys.executable, str(HERE / "run_cli.py"), "--data-dir", str(self.root / "data"), *args],
            env=env,
            capture_output=True, text=True, check=check, stdin=subprocess.DEVNULL,
        )

    def submit(self, kind="thought"):
        response = self.cli("submit", self.task, "--kind", kind, "--gleaner-command", FAKE,
                            "--gleaner-config", str(self.config), "--project-id", "test")
        self.root_id = json.loads(response.stdout)["slice_id"]

    def advance(self, **opts):
        return self.cli("advance", self.task, "--gleaner-command", FAKE, **opts)

    @property
    def state(self):
        return read(self.cycle / "state.json")

    def node(self, question):
        return next(n for n in self.state["nodes"].values() if n["question"] == question)

    def submission(self, sid):
        base = self.cycle if sid == self.root_id else self.cycle / "slices" / sid
        return read(base / "submission.json")

    def inputs(self, sid):
        """Return (Gleaner path, role, placed text) for each material of the slice, in order."""
        record = self.submission(sid)
        entry = next(s for s in self.state["slices"] if s["slice_id"] == sid)
        sources = record["submission"]["payload"]["sources"]
        return [(path, item["role"], (Path(record["source_root"]) / path).read_text())
                for path, item in zip(sources, entry["inputs"], strict=True)]

    def status(self, sid, state, revision=0):
        put(self.root / "status" / sid, {"state": state, "checkpoint_revision": revision,
                                         "reason": "fixture reason"})

    def complete(self, sid, action=None, children=(), summary="Verified.", source=-1, answer="Final answer"):
        record = self.submission(sid)
        payload = record["submission"]["payload"]
        refs = payload["sources"]
        evidence = refs[source]
        decision = {"decision_version": 1, "action": action, "title": "Decision",
                    "reasoning": "Reviewed.", "open_questions": [],
                    "evidence": [{"source": evidence, "note": "Evidence"}]}
        if action == "spawn":
            decision["children"] = [
                {"key": f"q{i}", "kind": kind, "question": question, "expected_output": "Measure",
                 "completion_criteria": "Cite evidence", "inputs": [refs[index]] if index is not None else []}
                for i, (kind, question, index) in enumerate(children)]
        elif action == "answer":
            decision["answer"] = answer
        elif action == "stop":
            decision["stop_reason"] = "Missing evidence"
        external = record["gleaner_task_id"]
        put(self.root / "artifacts" / external / "result.json", {
            "artifact_version": 1, "task_id": external, "goal": payload["goal"], "summary": summary,
            "fields": {"summary": summary, "decision_json": json.dumps(decision)},
            "source_references": [evidence]})
        self.status(sid, "succeeded")
