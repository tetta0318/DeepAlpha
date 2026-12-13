"""Publish immutable cycle output files. write_report and write_changes store or verify one file each."""

import hashlib
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .errors import check_cycle


class ResultConflict(ValueError):
    """An existing immutable output has different content."""


def write_once(path: Path, data: bytes, *, verify_only=False) -> str:
    """Publish a complete file without overwriting a concurrent winner and return its SHA-256."""
    try:
        existing = path.read_bytes()
    except FileNotFoundError:
        if verify_only:
            raise
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as pending:
            temporary = Path(pending.name)
            try:
                pending.write(data)
                pending.flush()
                os.fsync(pending.fileno())
                try:
                    os.link(temporary, path)
                except FileExistsError:
                    existing = path.read_bytes()
                else:
                    existing = data
            finally:
                temporary.unlink(missing_ok=True)
    if existing != data:
        raise ResultConflict(f"Existing file differs: {path.name}")
    return hashlib.sha256(data).hexdigest()


def write_report(directory: Path, text: str, *, verify_only=False, cycle: int = 1) -> str:
    """Publish cycles/<n>/report.md once, or verify the existing file of a closed cycle."""
    return write_once(directory / "cycles" / str(check_cycle(cycle)) / "report.md", text.encode("utf-8"), verify_only=verify_only)


def write_changes(directory: Path, text: str, *, verify_only=False, cycle: int) -> str:
    """Publish cycles/<n>/changes.md once (n >= 2), or verify the existing file of a closed cycle."""
    if check_cycle(cycle) < 2:
        raise ValueError("Only a cycle after the first has a changes file.")
    return write_once(directory / "cycles" / str(cycle) / "changes.md", text.encode("utf-8"), verify_only=verify_only)
