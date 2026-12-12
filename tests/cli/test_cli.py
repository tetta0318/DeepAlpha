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
                    {
                        "task_id": task_id, "request": expected_request, "status": "created",
                        "effort": "standard", "format": "report", "priority": "normal",
                        "scope": None, "attachments": [], "cycle": 1,
                        "schedule": {"mode": "once", "max_cycles": None},
                    },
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

    def test_options_and_copied_attachments(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            sources = [root / folder / "same.txt" for folder in ("first", "second")]
            for index, source in enumerate(sources):
                source.parent.mkdir()
                source.write_bytes(bytes([index]))
            created = self.run_cli(
                directory, "--data-dir", "data", "create", "Request",
                "--effort", "detailed", "--format", "ranking", "--priority", "high",
                "--scope", "2025", "--repeat", "3",
                "--attach", str(sources[0]), "--attach", str(sources[1]),
            )
            self.assertEqual(created.returncode, 0, created.stderr)
            task_id = created.stdout.strip()
            for source in sources:
                source.rename(source.with_suffix(".moved"))
            shown = self.run_cli(directory, "--data-dir", "data", "show", task_id)
            self.assertEqual(shown.returncode, 0, shown.stderr)
            record = json.loads(shown.stdout)
            self.assertEqual(record["effort"], "detailed")
            self.assertEqual(record["format"], "ranking")
            self.assertEqual(record["priority"], "high")
            self.assertEqual(record["scope"], "2025")
            self.assertEqual(record["schedule"], {"mode": "count", "max_cycles": 3})
            self.assertEqual(record["cycle"], 1)
            task = root / "data" / "tasks" / task_id
            paths = ["attachments/1/same.txt", "attachments/2/same.txt"]
            self.assertEqual(
                record["attachments"],
                [{"path": path, "name": "same.txt"} for path in paths],
            )
            self.assertEqual([(task / path).read_bytes() for path in paths], [b"\x00", b"\x01"])
            cycle = json.loads((task / "cycles/1/state.json").read_text(encoding="utf-8"))
            self.assertEqual(cycle, {"cycle": 1, "slices": []})

    def test_legacy_task_and_continuous_schedule(self):
        with TemporaryDirectory() as directory:
            legacy_id = "c0a42713-c3da-4d72-afc5-a882883a4780"
            legacy = Path(directory) / "data" / "tasks" / legacy_id
            legacy.mkdir(parents=True)
            (legacy / "task.json").write_text(
                json.dumps({"task_id": legacy_id, "request": "Old", "status": "created"}),
                encoding="utf-8",
            )
            created = self.run_cli(
                directory, "--data-dir", "data", "create", "New", "--repeat", "continuous"
            )
            self.assertEqual(created.returncode, 0, created.stderr)
            for task_id, mode, cycle in [(legacy_id, "once", None),
                                         (created.stdout.strip(), "continuous", 1)]:
                shown = self.run_cli(directory, "--data-dir", "data", "show", task_id)
                self.assertEqual(shown.returncode, 0, shown.stderr)
                record = json.loads(shown.stdout)
                self.assertEqual(record["schedule"], {"mode": mode, "max_cycles": None})
                self.assertEqual(record["cycle"], cycle)
                self.assertEqual(record["attachments"], [])
                self.assertEqual(record["effort"], "standard")

    def test_missing_attachment_or_invalid_repeat(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "source.txt").write_text("Source", encoding="utf-8")
            for args, code in [
                (["--attach", "source.txt", "--attach", "missing.txt"], 1),
                (["--repeat", "1"], 2),
            ]:
                failure = self.run_cli(directory, "--data-dir", "data", "create", "Request", *args)
                self.assertEqual(failure.returncode, code)
                self.assertEqual(failure.stdout, "")
                self.assertTrue(failure.stderr)
                self.assertEqual(list((root / "data" / "tasks").glob("*/task.json")), [])
