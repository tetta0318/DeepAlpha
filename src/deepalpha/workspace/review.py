"""Read one review material version and keep it as an immutable copy under review/sources/<sha256>.md.

Public: ReviewError, MAX_BYTES, read_source, store_source, read_stored, save_probe, read_probe, probe_records. Depends only on atomic; knows nothing of ops.json.
"""

import hashlib
import json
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


def probe_records(directory: Path, cycle: int) -> list[dict]:
    """Return the saved source probes started from closed cycle ``cycle``, oldest first."""
    folder = directory / "review" / "probes"
    if not folder.is_dir():
        return []
    names = sorted((int(p.stem.split("-")[1]), p.name) for p in folder.glob(f"{cycle}-*.json")
                   if p.stem.split("-")[1].isdecimal())
    return [json.loads((folder / name).read_text(encoding="utf-8")) for _, name in names]


def save_probe(directory: Path, record: dict) -> dict:
    """Publish ``record`` as review/probes/<cycle>-<serial>.json once; return its {path, sha256} reference."""
    data = (json.dumps(record, ensure_ascii=False, indent=1) + "\n").encode("utf-8")
    path = f"review/probes/{record['cycle']}-{record['serial']}.json"
    target = directory / path
    try:
        if target.exists():
            if target.read_bytes() != data:
                raise ReviewError("The saved probe differs.", code="cycle_transition_conflict")
        else:
            target.parent.mkdir(parents=True, exist_ok=True)
            replace_bytes(target, data)
    except OSError as exc:
        raise ReviewError(f"The probe cannot be stored: {exc.strerror}.") from exc
    return {"path": path, "sha256": hashlib.sha256(data).hexdigest()}


def read_probe(directory: Path, ref: dict) -> dict:
    """Return the probe record of ``ref`` after checking its hash."""
    try:
        data = (directory / ref["path"]).read_bytes()
        record = json.loads(data)
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise ReviewError("The stored probe is missing or invalid.") from exc
    if hashlib.sha256(data).hexdigest() != ref["sha256"]:
        raise ReviewError("The stored probe changed.")
    return record
