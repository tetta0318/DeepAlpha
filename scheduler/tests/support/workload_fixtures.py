"""Shared fixtures for workload tests: a recording git runner double, a sample submission and result builders."""

import os

from allowance_scheduler.interfaces import ExecutionProfile
from allowance_scheduler.workloads.deepalpha_dev import RunResult

from .fake_appserver import result_json

EXEC = ExecutionProfile("gpt-synthetic", "medium", "default")
BASE = "b" * 40
CAND = "c" * 40
SUBMISSION = {
    "schema_version": 1, "project_id": "handbook", "idempotency_key": "summarize-onboarding-v2",
    "workload": {"kind": "document-synthesis", "version": 1}, "priority": 10, "dependencies": [],
    "deadline_at": None, "slices": ["whole-section", "one-source"],
    "payload": {"goal": "Summarize the onboarding checklist", "sources": ["orientation.md", "first-week.md"],
                "required_fields": ["summary", "source_references"]},
}


class FakeGit:
    """Runner double: records commands and simulates the handful of git calls the workload makes."""

    def __init__(self):
        self.calls = []
        self.head = BASE
        self.dirty = ""
        self.ancestor = 0
        self.known_base = BASE

    def __call__(self, args, cwd=None):
        self.calls.append((list(args), cwd))
        a = list(args)[1:]
        if a[:2] == ["rev-parse", "--verify"] and a[2].endswith("^{commit}"):
            return RunResult(0, self.known_base + "\n") if self.known_base.startswith(a[2][:7]) else RunResult(1)
        if a[:3] == ["rev-parse", "--verify", "--quiet"]:
            return RunResult(1)
        if a[:2] == ["worktree", "add"]:
            os.makedirs(a[4] if a[2] == "-b" else a[2])
            return RunResult(0)
        if a[:3] == ["rev-parse", "--verify", "HEAD"]:
            return RunResult(0, self.head + "\n")
        if a[:2] == ["merge-base", "--is-ancestor"]:
            return RunResult(self.ancestor)
        if a[:2] == ["status", "--porcelain"]:
            return RunResult(0, self.dirty)
        if a[:2] == ["add", "-A"]:
            return RunResult(0)
        if "commit" in a:
            self.head, self.dirty = CAND, ""
            return RunResult(0)
        if a[:2] == ["diff", "--binary"]:
            return RunResult(0, "diff --git a/x b/x\n+change\n")
        return RunResult(1, "", "unexpected")

    @property
    def verbs(self):
        out = []
        for args, _ in self.calls:
            rest = args[1:]
            while rest[:1] == ["-c"]:
                rest = rest[2:]
            out.append(rest[0])
        return out


DEV_PAYLOAD = {"repository": "deepalpha", "base_commit": BASE[:12], "change_scope": "Add the widget",
               "acceptance_criteria": ["widget exists"], "verification_commands": ["pytest -q", "ruff check ."]}


def dev_output(status="completed", candidate=None, checks=None, base=BASE, **kw):
    checks = [{"command": "pytest -q", "exit_code": 0, "summary": "ok"},
              {"command": "ruff check .", "exit_code": 0, "summary": "ok"}] if checks is None else checks
    return result_json(status, "did it", {"base_commit": base, "candidate_commit": candidate, "checks": checks,
                                          "changes_summary": "added widget"}, **kw)
