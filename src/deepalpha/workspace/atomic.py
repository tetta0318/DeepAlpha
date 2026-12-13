"""Atomic file replacement helpers. Standard library only; the package ``__init__`` re-exports them."""

from pathlib import Path
from tempfile import NamedTemporaryFile


def replace_text(path: Path, text: str) -> None:
    replace_bytes(path, text.encode("utf-8"))


def replace_bytes(path: Path, data: bytes) -> None:
    pending = NamedTemporaryFile(mode="wb", dir=path.parent, delete=False)
    temporary = Path(pending.name)
    try:
        with pending:
            pending.write(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
