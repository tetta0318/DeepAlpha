"""Verify the Gleaner submission contract and local source validation."""

import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from deepalpha.gleaner import (
    GleanerError, build_document_submission, document_result, document_status, document_statuses,
    enqueue_document, file_digest, stage_source, submission_target,
)
from deepalpha.gleaner.client import checked_config, run_command
from deepalpha.workflow.submit import register_submission


FIXTURES = Path(__file__).resolve().parents[2] / "docs" / "fixtures"


class SubmissionTests(TestCase):
    def setUp(self):
        self.example = json.loads(
            (FIXTURES / "general-research-submission.json").read_text(encoding="utf-8")
        )
        self.arguments = {
            "project_id": self.example["project_id"],
            "task_id": str(uuid4()),
            "cycle": 1,
            "slice_id": str(uuid4()),
            "question": self.example["payload"]["goal"],
            "source_root": FIXTURES,
            "sources": self.example["payload"]["sources"],
        }

    def test_fixed_submission(self):
        actual = build_document_submission(**self.arguments)
        task_id, slice_id = self.arguments["task_id"], self.arguments["slice_id"]
        expected = {**self.example, "idempotency_key": f"deepalpha:{task_id}:1:{slice_id}"}
        self.assertEqual(actual, expected)

    def test_idempotency_key_uses_all_three_identifiers(self):
        initial = build_document_submission(**self.arguments)["idempotency_key"]
        self.assertEqual(build_document_submission(**self.arguments)["idempotency_key"], initial)
        for field, value in (("cycle", 2), ("task_id", str(uuid4())), ("slice_id", str(uuid4()))):
            with self.subTest(field=field):
                alternate = build_document_submission(**{**self.arguments, field: value})
                self.assertNotEqual(alternate["idempotency_key"], initial)

    def test_invalid_source_references(self):
        with TemporaryDirectory() as directory:
            outer = Path(directory)
            root = outer / "sources"
            root.mkdir()
            (root / "subdir").mkdir()
            outside = outer / "outside.md"
            outside.write_text("Outside", encoding="utf-8")
            (root / "link.md").symlink_to(outside)
            inputs = [[], [str(outside)], ["../outside.md"], ["link.md"], ["missing"], ["subdir"]]
            for sources in inputs:
                with self.subTest(sources=sources), self.assertRaises(ValueError):
                    build_document_submission(
                        **{**self.arguments, "sources": sources, "source_root": root}
                    )

    def test_invalid_slice_identity(self):
        for field, value in [
            ("cycle", True), ("cycle", 0), ("cycle", 1.5),
            ("task_id", "unknown"), ("slice_id", self.arguments["slice_id"].upper()),
        ]:
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                build_document_submission(**{**self.arguments, field: value})

    def test_default_arguments_equal_explicit_defaults(self):
        explicit = build_document_submission(
            **self.arguments, required_fields=("summary", "source_references"),
            slices=("one-source", "whole-section"))
        self.assertEqual(explicit, build_document_submission(**self.arguments))

    # 3A-05: required fields and slices.
    def test_thought_fields_and_slices(self):
        actual = build_document_submission(
            **self.arguments, required_fields=["summary", "decision_json", "source_references"],
            slices=["whole-section"])
        self.assertEqual(actual["slices"], ["whole-section"])
        self.assertEqual(
            actual["payload"]["required_fields"], ["summary", "decision_json", "source_references"])
        self.assertEqual(actual["payload"]["sources"], self.arguments["sources"])

    def test_invalid_fields_and_slices(self):
        for field, value in [
            ("required_fields", ["summary"]), ("required_fields", ["source_references"]),
            ("required_fields", ["summary", "source_references", "extra"]),
            ("required_fields", ["summary", "source_references", "summary"]),
            ("required_fields", ["summary", "source_references", "decision_json", "decision_json"]),
            ("required_fields", "summary"), ("required_fields", []),
            ("slices", []), ("slices", ["unknown"]), ("slices", ["whole-section", "whole-section"]),
            ("slices", "whole-section"), ("slices", [1]),
        ]:
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                build_document_submission(**{**self.arguments, field: value})


def completed(code, out="", err=""):
    return subprocess.CompletedProcess([], code, out, err)


def envelope(**extra):
    return json.dumps({"schema": 1, "ok": True, "command": "status", **extra})


TASK = "a" * 32


class ReasonCodeTests(TestCase):  # 5A-13
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = self.root / "config.json"
        self.config.write_text(json.dumps({"paths": {
            "workspace_roots": {"document-synthesis": "staged"}, "artifact_root": "artifacts"}}))
        (self.root / "staged").mkdir()
        (self.root / "artifacts" / TASK).mkdir(parents=True)

    def code(self, call, *args):
        with self.assertRaises(GleanerError) as caught:
            call(*args)
        return caught.exception.code, caught.exception.transient, str(caught.exception)

    def command(self, effect, expected, message=None):
        run = {"side_effect": effect} if isinstance(effect, BaseException) else {"return_value": effect}
        with patch("deepalpha.gleaner.client.subprocess.run", **run):
            code, transient, text = self.code(run_command, "g", self.config, "status")
        self.assertEqual((code, transient), expected)
        if message:
            self.assertEqual(text, message)

    def test_run_command_codes(self):
        error = lambda code: json.dumps({"schema": 1, "ok": False, "command": "enqueue", "error": {"code": code, "message": "m"}})
        self.command(subprocess.TimeoutExpired("g", 60), ("command_timeout", True),
                     "Could not read a Gleaner status response.")
        self.command(UnicodeDecodeError("utf-8", b"", 0, 1, "bad"), ("response_unreadable", True))
        self.command(completed(1), ("command_failed", True), "Gleaner status failed: 1")
        self.command(completed(4, error("idempotency_conflict")), ("idempotency_conflict", False),
                     "Gleaner status failed: m")
        self.command(completed(1, error("command_failed")), ("command_failed", False))
        self.command(completed(1, error("brand_new_code")), ("brand_new_code", False))
        self.command(completed(0, "not json"), ("response_unreadable", True), "Invalid Gleaner status response.")
        self.command(completed(0, json.dumps({"schema": 2, "ok": True, "command": "status"})),
                     ("response_invalid", False), "Invalid Gleaner status response.")

    def test_config_and_status_codes(self):
        self.assertEqual(self.code(checked_config, self.config, "0" * 64)[:2], ("config_changed", False))
        digest = hashlib.sha256(self.config.read_bytes()).hexdigest()
        row = {"task_id": TASK, "project_id": "p", "workload": "document-synthesis v1",
               "state": "queued", "checkpoint_revision": 0}
        cases = [
            ((TASK[:5], "p"), {"tasks": {"list": [row]}}, "task_id_unconfirmed"),
            ((TASK, "p"), {"tasks": []}, "response_invalid"),
            ((TASK, "p"), {"tasks": {"list": []}}, "status_task_missing"),
            ((TASK, "other"), {"tasks": {"list": [row]}}, "status_task_missing"),
            ((TASK, "p"), {"tasks": {"list": [{**row, "state": "weird"}]}}, "status_unknown_state"),
            ((TASK, "p"), {"tasks": {"list": [{**row, "checkpoint_revision": -1}]}}, "response_invalid"),
        ]
        for (task, project), response, expected in cases:
            with self.subTest(expected=expected), patch(
                    "deepalpha.gleaner.collect.run_command", return_value=response):
                self.assertEqual(self.code(document_status, "g", self.config, digest, task, project)[:2],
                                 (expected, False))

    def test_result_codes(self):
        raw = self.config.read_bytes()
        digest = hashlib.sha256(raw).hexdigest()
        payload = {"goal": "G", "sources": ["s"], "required_fields": ["summary", "source_references"]}
        call = (document_result, self.config, digest, TASK, payload)
        self.assertEqual(self.code(*call)[:2], ("result_unavailable", True))
        path = self.root / "artifacts" / TASK / "result.json"
        path.write_text("not json")
        self.assertEqual(self.code(*call)[:2], ("result_unavailable", True))
        path.write_text(json.dumps({"artifact_version": 1, "task_id": TASK, "goal": "other", "summary": "x"}))
        self.assertEqual(self.code(*call)[:2], ("result_invalid", False))
        empty = self.root / "empty.json"
        empty.write_text(json.dumps({"paths": {"artifact_root": ""}}))
        empty_digest = hashlib.sha256(empty.read_bytes()).hexdigest()
        self.assertEqual(self.code(document_result, empty, empty_digest, TASK, payload)[:2],
                         ("config_invalid", False))

    def test_enqueue_codes(self):
        broken = self.root / "broken.json"
        broken.write_text(json.dumps({"paths": {"workspace_roots": {"document-synthesis": ""}}}))
        self.assertEqual(self.code(submission_target, broken)[:2], ("config_invalid", False))
        self.assertEqual(self.code(file_digest, self.root / "missing")[:2], ("source_unreadable", False))
        source = self.root / "source.txt"
        source.write_text("one")
        digest = file_digest(source)
        stage_source(self.root / "staged", "a/b.txt", source, digest)
        (self.root / "staged/a/b.txt").write_text("changed")
        self.assertEqual(self.code(stage_source, self.root / "staged", "a/b.txt", source, digest)[:2],
                         ("staged_source_changed", False))
        config_digest = hashlib.sha256(self.config.read_bytes()).hexdigest()
        bad = {"schema": 1, "ok": True, "command": "enqueue", "project_id": "p", "task_id": "zz"}
        with patch("deepalpha.gleaner.enqueue.run_command", return_value=bad):
            self.assertEqual(self.code(enqueue_document, "g", self.config, config_digest,
                                       {"project_id": "p"})[:2], ("response_invalid", False))

    def test_register_codes(self):
        staged = self.root / "staged" / "f.txt"
        staged.write_text("x")
        record = {"source_root": str(self.root / "staged"), "source_sha256": {"f.txt": file_digest(staged)},
                  "gleaner_config": str(self.config), "gleaner_config_sha256": "d",
                  "submission": {}, "gleaner_task_id": TASK}
        with patch("deepalpha.workflow.submit.enqueue_document", return_value=("b" * 32, False)):
            self.assertEqual(self.code(register_submission, record, "g")[:2], ("task_id_mismatch", False))
        staged.write_text("y")
        self.assertEqual(self.code(register_submission, record, "g")[:2], ("staged_source_changed", False))


class BatchStatusTests(TestCase):  # 5A-14 (old shape), 5A-15 (one call)
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.config = Path(tmp.name) / "config.json"
        self.config.write_text("{}")
        self.digest = hashlib.sha256(b"{}").hexdigest()

    def test_one_call_and_mapping(self):
        rows = [{"task_id": t * 32, "project_id": "p", "workload": "document-synthesis v1",
                 "state": "active", "checkpoint_revision": 1, "retry_at": "T",
                 "attempts": [{"ordinal": 1}, {"ordinal": 2, "attempt_id": "x", "recovery_reason": "r"}]}
                for t in "ab"]
        response = {"tasks": {"list": rows}, "now": "N", "categories": ["paused"], "reasons": ["why"],
                    "control": {"paused": True}, "decision": {"action": "wait"},
                    "outstanding_settlement": [{"attempt_id": "x", "phase": "p"}, "junk"]}
        with patch("deepalpha.gleaner.collect.run_command", return_value=response) as call:
            answer = document_statuses("g", self.config, self.digest, "p", ["a" * 32, "c" * 32])
        self.assertEqual(call.call_count, 1)
        found = answer["tasks"]["a" * 32]
        self.assertEqual((found["status"], found["retry_at"], found["attempt"]["recovery_reason"]),
                         ("partial", "T", "r"))
        self.assertEqual(answer["tasks"]["c" * 32].code, "status_task_missing")
        scheduler = answer["scheduler"]
        self.assertEqual((scheduler["now"], scheduler["categories"], scheduler["control"]),
                         ("N", ["paused"], {"paused": True, "stopped": None}))
        self.assertEqual(scheduler["outstanding_settlement"][0]["attempt_id"], "x")

    def test_old_shape_is_not_an_error(self):
        row = {"task_id": TASK, "project_id": "p", "workload": "document-synthesis v1",
               "state": "queued", "checkpoint_revision": 0}
        with patch("deepalpha.gleaner.collect.run_command", return_value={"tasks": {"list": [row]}}):
            answer = document_statuses("g", self.config, self.digest, "p", [TASK])
        self.assertEqual(answer["tasks"][TASK]["attempt"], None)
        self.assertEqual(answer["scheduler"]["categories"], None)
        self.assertEqual(answer["scheduler"]["outstanding_settlement"], None)
