"""Review material store (7B-03): reading one version, the immutable copy and the refusals."""

import hashlib
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from deepalpha.workspace import MAX_REVIEW_BYTES, ReviewError, read_source, read_stored, store_source


class ReviewStoreTests(TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.task = self.root / "task"
        self.task.mkdir()

    def write(self, data, name="source.md"):
        path = self.root / name
        path.write_bytes(data)
        return path

    def refused(self, path):
        with self.assertRaises(ReviewError) as caught:
            read_source(path)
        self.assertEqual(caught.exception.code, "review_source_invalid")

    def test_7b03_same_bytes_are_hashed_and_stored_as_read(self):
        data = "夜勤は3人\n".encode()
        ref = store_source(self.task, read_source(self.write(data)))
        digest = hashlib.sha256(data).hexdigest()
        self.assertEqual(ref, {"path": f"review/sources/{digest}.md", "sha256": digest, "bytes": len(data)})
        self.assertEqual((self.task / ref["path"]).read_bytes(), data)
        self.assertEqual(store_source(self.task, data), ref)  # again: the same immutable copy
        self.assertEqual(read_stored(self.task, ref), data)

    def test_7b03_exactly_one_mib_is_accepted_and_more_is_refused(self):
        self.assertEqual(len(read_source(self.write(b"a" * MAX_REVIEW_BYTES))), MAX_REVIEW_BYTES)
        self.refused(self.write(b"a" * (MAX_REVIEW_BYTES + 1)))

    def test_7b03_invalid_files_are_refused_with_the_reason(self):
        self.refused(self.write(b"\xff\xfe broken"))
        self.refused(self.write(b""))
        self.refused(self.write(b" \n\t"))
        self.refused(self.root / "missing.md")
        self.refused(self.root)  # a directory
        target = self.write(b"text", "target.md")
        link = self.root / "link.md"
        link.symlink_to(target)
        self.refused(link)
        fifo = self.root / "fifo.md"
        os.mkfifo(fifo)
        self.refused(fifo)

    def test_7b03_stored_copy_is_never_replaced_and_changes_are_found(self):
        ref = store_source(self.task, b"original")
        stored = self.task / ref["path"]
        stored.write_bytes(b"tampered")
        with self.assertRaises(ReviewError):
            read_stored(self.task, ref)
        with self.assertRaises(ReviewError):
            store_source(self.task, b"original")  # the name is taken by other bytes
        self.assertEqual(stored.read_bytes(), b"tampered")
        stored.unlink()
        with self.assertRaises(ReviewError):
            read_stored(self.task, ref)
