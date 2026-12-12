"""Exercise task creation and lookup through the package entry point."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest import TestCase
from uuid import UUID


class CliTests(TestCase):
    def run_cli(self, directory, *args):
        source = Path(__file__).absolute().parents[2] / "src"
        return subprocess.run(
            [sys.executable, "-m", "deepalpha", *args],
            cwd=directory,
            env={**os.environ, "PYTHONPATH": str(source)},
            capture_output=True,
            text=True,
        )

    def test_round_trip_and_data_isolation(self):
        request = " 図書館の夜間開館案の利点と未確認事項を整理する\n "
        with TemporaryDirectory() as directory:
            first = self.run_cli(directory, "--data-dir", "data", "create", request)
            second = self.run_cli(directory, "--data-dir", "data", "create", "Other")
            self.assertEqual(first.returncode, 0, first.stderr)
            self.assertEqual(second.returncode, 0, second.stderr)
            first_id, second_id = first.stdout.strip(), second.stdout.strip()
            self.assertEqual(UUID(first_id).version, 4)
            self.assertNotEqual(first_id, second_id)

            for task_id, expected_request in [(first_id, request), (second_id, "Other")]:
                shown = self.run_cli(directory, "--data-dir", "data", "show", task_id)
                self.assertEqual(shown.returncode, 0, shown.stderr)
                self.assertEqual(
                    json.loads(shown.stdout),
                    {"task_id": task_id, "request": expected_request, "status": "created"},
                )

            missing = self.run_cli(directory, "--data-dir", "other", "show", first_id)
            self.assertEqual(missing.returncode, 1)
            self.assertEqual(missing.stdout, "")
            self.assertTrue(missing.stderr)

    def test_bad_arguments(self):
        with TemporaryDirectory() as directory:
            for args in [("create", "x"), ("--data-dir", "data", "create", " \n"),
                         ("--data-dir", "data", "show", "../invalid")]:
                with self.subTest(args=args):
                    failure = self.run_cli(directory, *args)
                    self.assertEqual(failure.returncode, 2)
                    self.assertEqual(failure.stdout, "")
                    self.assertTrue(failure.stderr)
            self.assertFalse((Path(directory) / "data").exists())
