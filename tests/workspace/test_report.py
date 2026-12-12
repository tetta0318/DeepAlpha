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
