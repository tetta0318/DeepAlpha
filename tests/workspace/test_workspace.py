"""Check record validation and the publication boundary in workspace."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from deepalpha.workspace import InvalidTaskRecord, load_task, save_task


class WorkspaceTests(TestCase):
    def test_invalid_records(self):
        task_id = str(uuid4())
        record = {"task_id": task_id, "request": "Request", "status": "created"}
        with TemporaryDirectory() as directory:
            data_dir = Path(directory)
            save_task(data_dir, record)
            path = data_dir / "tasks" / task_id / "task.json"
            for contents in [b"\xff", b"{", b"{}", b"[]"]:
                with self.subTest(contents=contents):
                    path.write_bytes(contents)
                    with self.assertRaises(InvalidTaskRecord):
                        load_task(data_dir, task_id)

    def test_failed_publication_preserves_already_saved_task(self):
        first = {"task_id": str(uuid4()), "request": "First", "status": "created"}
        second = {"task_id": str(uuid4()), "request": "Second", "status": "created"}
        with TemporaryDirectory() as directory:
            data_dir = Path(directory)
            save_task(data_dir, first)
            with patch.object(Path, "replace", side_effect=OSError("publication failed")):
                with self.assertRaisesRegex(OSError, "publication failed"):
                    save_task(data_dir, second)
            with self.assertRaises(FileNotFoundError):
                load_task(data_dir, second["task_id"])
            self.assertEqual(load_task(data_dir, first["task_id"]), first)
