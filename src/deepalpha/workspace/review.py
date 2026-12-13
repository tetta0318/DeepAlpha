"""Read one review material version and keep it as an immutable copy under review/sources/<sha256>.md.

Public: ReviewError, MAX_BYTES, read_source, store_source, read_stored. Depends only on atomic; knows nothing of ops.json.
"""

import hashlib
import os
from pathlib import Path
import stat

from .atomic import replace_bytes

MAX_BYTES = 1024 * 1024


class ReviewError(ValueError):
    """A review material or review request is refused; ``code`` is the stable reason."""

    def __init__(self, message: str, code: str = "review_source_invalid"):
        super().__init__(message)
        self.code = code


def read_source(path: Path) -> bytes:
    """Read a regular, non-link, non-empty UTF-8 file of at most 1 MiB in one read; return the bytes."""
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:  # includes a symbolic link (ELOOP) and a missing file
        raise ReviewError(f"The review material cannot be opened: {exc.strerror}.") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ReviewError("The review material is not a regular file.")
        if info.st_size > MAX_BYTES:
            raise ReviewError("The review material is larger than 1 MiB.")
    except BaseException:
        os.close(fd)
        raise
    with os.fdopen(fd, "rb") as file:
        try:
            data = file.read(MAX_BYTES + 1)  # the one read: these bytes are hashed and stored
        except OSError as exc:
            raise ReviewError(f"The review material cannot be read: {exc.strerror}.") from exc
    if len(data) > MAX_BYTES:
        raise ReviewError("The review material is larger than 1 MiB.")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReviewError("The review material is not UTF-8 text.") from exc
    if not text.strip():
        raise ReviewError("The review material is empty.")
    return data


def store_source(directory: Path, data: bytes) -> dict:
    """Publish ``data`` as review/sources/<sha256>.md (idempotent); return its {path, sha256, bytes} reference."""
    digest = hashlib.sha256(data).hexdigest()
    path = directory / "review" / "sources" / f"{digest}.md"
    try:
        if path.exists():
            if path.read_bytes() != data:
                raise ReviewError("The stored review material differs from its hash.")
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            replace_bytes(path, data)
    except OSError as exc:
        raise ReviewError(f"The review material cannot be stored: {exc.strerror}.") from exc
    return {"path": f"review/sources/{digest}.md", "sha256": digest, "bytes": len(data)}


def read_stored(directory: Path, ref: dict) -> bytes:
    """Return the stored bytes of ``ref`` after checking them against its hash and size."""
    try:
        data = (directory / ref["path"]).read_bytes()
    except (OSError, KeyError, TypeError) as exc:
        raise ReviewError("The stored review material is missing.") from exc
    if hashlib.sha256(data).hexdigest() != ref["sha256"] or len(data) != ref["bytes"]:
        raise ReviewError("The stored review material changed.")
    return data
