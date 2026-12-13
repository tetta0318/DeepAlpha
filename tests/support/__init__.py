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


def catalog_bytes(**changes):
    """A valid source catalog with a searchable source and a plain one, as file bytes."""
    data = {"catalog_version": 1, "user_agent": "DeepAlphaTest/1.0", "pdf_command": None, "entries": [
        {"id": "gov-stats", "description": "政府統計の公開ページ", "terms": "統計 人口", "min_interval_seconds": 2,
         "domains": ["stats.example.go.jp", "data.example.go.jp"],
         "search": "https://stats.example.go.jp/search?q={query}",
         "seeds": ["https://stats.example.go.jp/", "https://data.example.go.jp/top"]},
        {"id": "lib-docs", "description": "図書館の案内", "terms": "開館 時間", "min_interval_seconds": 2,
         "domains": ["lib.example.org"], "search": None, "seeds": []}]}
    return json.dumps({**data, **changes}, ensure_ascii=False).encode("utf-8")


def snapshot(root):
    """Map every file (bytes) and directory (None) under root, ignoring lock files."""
    return {p.relative_to(root).as_posix(): p.read_bytes() if p.is_file() else None
            for p in sorted(root.rglob("*")) if not p.name.endswith(".lock")}


class Scenario:
    cycle_number = 1
    v2 = False  # complete() writes version 2 decisions (claims on answers) for a version 2 cycle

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

    def use_cycle(self, number, root_id=None):
        """Point the cycle-dependent helpers (cycle, state, submission, fake locks) at cycle ``number``."""
        self.cycle_number = number
        self.cycle = self.directory / f"cycles/{number}"
        if root_id is not None:
            self.root_id = root_id

    def cli(self, *args, check=True, stop="", ids=(), stop_at=None):
        env = {**os.environ, "PYTHONPATH": str(HERE.parents[1] / "src"),
               "LOCK_TASK": getattr(self, "task", ""), "LOCK_CYCLE": str(self.cycle_number), "STOP_AFTER": stop, "TEST_IDS": json.dumps(ids),
               **getattr(self, "env", {})}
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

    def edit_decision(self, sid, edit):
        record = self.submission(sid)
        file = self.root / "artifacts" / record["gleaner_task_id"] / "result.json"
        artifact = read(file)
        decision = json.loads(artifact["fields"]["decision_json"])
        edit(decision, record["submission"]["payload"]["sources"])
        artifact["fields"]["decision_json"] = json.dumps(decision)
        put(file, artifact)

    def complete(self, sid, action=None, children=(), summary="Verified.", source=-1, answer="Final answer",
                 open_questions=()):
        record = self.submission(sid)
        payload = record["submission"]["payload"]
        refs = payload["sources"]
        evidence = refs[source]
        decision = {"decision_version": 2 if self.v2 else 1, "action": action, "title": "Decision",
                    "reasoning": "Reviewed.", "open_questions": list(open_questions),
                    "evidence": [{"source": evidence, "note": "Evidence"}]}
        if action == "spawn":
            decision["children"] = [
                {"key": f"q{i}", "kind": kind, "question": question, "expected_output": "Measure",
                 "completion_criteria": "Cite evidence", "inputs": [refs[i] for i in (index if isinstance(index, tuple) else (index,))] if index is not None else [],
                 **({"request": extra[0]} if extra else {})}  # an acquire child carries its request
                for i, (kind, question, index, *extra) in enumerate(children)]
        elif action == "answer":
            decision["answer"] = answer
            if self.v2:
                decision["claims"] = [{"statement": "結論", "basis": "inference", "sources": []}]
        elif action == "stop":
            decision["stop_reason"] = "Missing evidence"
        external = record["gleaner_task_id"]
        put(self.root / "artifacts" / external / "result.json", {
            "artifact_version": 1, "task_id": external, "goal": payload["goal"], "summary": summary,
            "fields": {"summary": summary, "decision_json": json.dumps(decision)},
            "source_references": [evidence]})
        self.status(sid, "succeeded")
