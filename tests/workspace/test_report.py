"""Check immutable report publication, verification and concurrent writers."""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from deepalpha.workspace import ResultConflict, write_report


class ReportTests(TestCase):
    def test_write_once(self):
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            path = directory / "cycles/1/report.md"
            with self.assertRaises(FileNotFoundError):
                write_report(directory, "本文\n", verify_only=True)

            def publish(text):
                try:
                    return write_report(directory, text)
                except ResultConflict:
                    return None

            with ThreadPoolExecutor(2) as pool:
                results = list(pool.map(publish, ["本文\n", "別の本文\n"]))
            self.assertEqual(results.count(None), 1)
            digest = sha256(path.read_bytes()).hexdigest()
            self.assertIn(digest, results)
            self.assertEqual(write_report(directory, path.read_text(), verify_only=True), digest)
            self.assertEqual(list(path.parent.iterdir()), [path])


class ChangesTests(TestCase):
    def test_7b01_changes_file_is_written_once_for_a_later_cycle(self):
        from deepalpha.workspace import write_changes
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            digest = write_changes(directory, "差分\n", cycle=2)
            self.assertEqual(digest, sha256("差分\n".encode()).hexdigest())
            self.assertEqual(write_changes(directory, "差分\n", verify_only=True, cycle=2), digest)
            self.assertEqual([p.name for p in (directory / "cycles/2").iterdir()], ["changes.md"])
            with self.assertRaises(ValueError):
                write_changes(directory, "差分\n", cycle=1)
            self.assertFalse((directory / "cycles/1").exists())

    def test_7b02_changed_or_missing_changes_file_is_a_conflict(self):
        from deepalpha.workspace import write_changes
        with TemporaryDirectory() as tmp:
            directory = Path(tmp)
            with self.assertRaises(FileNotFoundError):
                write_changes(directory, "差分\n", verify_only=True, cycle=2)
            write_changes(directory, "差分\n", cycle=2)
            (directory / "cycles/2/changes.md").write_text("改変\n")
            with self.assertRaises(ResultConflict):
                write_changes(directory, "差分\n", cycle=2)
            with self.assertRaises(ResultConflict):
                write_changes(directory, "差分\n", verify_only=True, cycle=2)
