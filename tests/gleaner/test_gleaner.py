"""Verify the Gleaner submission contract and local source validation."""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import uuid4

from deepalpha.gleaner import build_document_submission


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
