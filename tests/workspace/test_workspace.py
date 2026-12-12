"""Check record validation and the publication boundary in workspace."""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
from uuid import uuid4

from deepalpha.workflow import create_task, show_task
from deepalpha.workspace import InvalidTaskRecord


class WorkspaceTests(TestCase):
    def test_invalid_records(self):
        with TemporaryDirectory() as directory:
            data_dir = Path(directory)
            task_id = create_task(data_dir, "Request")
            path = data_dir / "tasks" / task_id / "task.json"
            for contents in [b"\xff", b"{", b"{}", b"[]"]:
                with self.subTest(contents=contents):
                    path.write_bytes(contents)
                    with self.assertRaises(InvalidTaskRecord):
                        show_task(data_dir, task_id)

    def test_failed_publication_preserves_already_saved_task(self):
        with TemporaryDirectory() as directory:
            data_dir = Path(directory)
            first = create_task(data_dir, "First")
            second = uuid4()
            with (
                patch("deepalpha.workflow.uuid4", return_value=second),
                patch.object(Path, "replace", side_effect=OSError("publication failed")),
            ):
                with self.assertRaisesRegex(OSError, "publication failed"):
                    create_task(data_dir, "Second")
            with self.assertRaises(FileNotFoundError):
                show_task(data_dir, str(second))
            self.assertEqual(show_task(data_dir, first)["request"], "First")

    def test_copy_failure_preserves_already_saved_task(self):
        with TemporaryDirectory() as directory:
            data_dir = Path(directory)
            first = create_task(data_dir, "First")
            source = data_dir / "source.txt"
            source.write_text("Source", encoding="utf-8")
            second = uuid4()

            def interrupted_copy(source, destination):
                destination.write_bytes(b"Partial copy")
                raise OSError("copy interrupted")

            with (
                patch("deepalpha.workflow.uuid4", return_value=second),
                patch("deepalpha.workspace.shutil.copyfile", side_effect=interrupted_copy),
            ):
                with self.assertRaisesRegex(OSError, "copy interrupted"):
                    create_task(data_dir, "Second", attachments=[source])
            with self.assertRaises(FileNotFoundError):
                show_task(data_dir, str(second))
            self.assertEqual(show_task(data_dir, first)["request"], "First")
