"""Files of one fetch (cycles/<n>/fetches/<id>/) and per-host records (sources/hosts/<host>.json).

Public: FetchFiles (mixed into InitialSubmission), HostRecords. Standard library only; the package
``__init__`` is the import point for other packages.
"""

import json
from pathlib import Path
import re
from uuid import UUID

from .atomic import replace_bytes
from .errors import InvalidTaskRecord

FETCH_FILES = frozenset({"acquire.json", "body.bin", "text.md", "fetch.json", "result.md"})
_HOST = re.compile(r"[a-z0-9.-]{1,253}")
ROBOTS_BODY_LIMIT = 512 * 1024


class FetchFiles:
    """Resolve, write once or replace, read and remove the five files of a fetch."""

    directory: Path
    cycle_number: int

    def fetch_file(self, fetch_id: str, name: str) -> Path:
        try:
            valid = isinstance(fetch_id, str) and str(UUID(fetch_id, version=4)) == fetch_id
        except ValueError:
            valid = False
        if not valid or name not in FETCH_FILES:
            raise InvalidTaskRecord("Invalid fetch file reference.")
        base = self.directory.resolve()
        path = base / "cycles" / str(self.cycle_number) / "fetches" / fetch_id / name
        if path.resolve() != path:
            raise InvalidTaskRecord("Invalid linked fetch file reference.")
        return path

    def write_fetch_file(self, fetch_id: str, name: str, data: dict | str | bytes, *, immutable: bool) -> None:
        path = self.fetch_file(fetch_id, name)
        if isinstance(data, dict):
            data = json.dumps(data, ensure_ascii=False) + "\n"
        raw = data.encode("utf-8") if isinstance(data, str) else data
        if immutable and path.exists():
            if path.read_bytes() != raw:
                raise InvalidTaskRecord(f"fetch_record_changed: saved fetch file has changed: {name}")
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_bytes(path, raw)

    def read_fetch_file(self, fetch_id: str, name: str) -> dict | str | bytes:
        """Return a dict for .json, text for .md, bytes for body.bin; FileNotFoundError when absent."""
        raw = self.fetch_file(fetch_id, name).read_bytes()
        if name == "body.bin":
            return raw
        try:
            text = raw.decode("utf-8")
            record = json.loads(text) if name.endswith(".json") else text
        except (ValueError, RecursionError):
            raise InvalidTaskRecord(f"fetch_record_changed: unreadable fetch file: {name}") from None
        if name.endswith(".json") and not isinstance(record, dict):
            raise InvalidTaskRecord(f"fetch_record_changed: invalid fetch record: {name}")
        return record

    def remove_fetch_file(self, fetch_id: str, name: str) -> None:
        self.fetch_file(fetch_id, name).unlink(missing_ok=True)


class HostRecords:
    """HostStore over sources/hosts/<host>.json; names are checked and the record is replaced atomically."""

    def __init__(self, directory: Path) -> None:
        self.base = Path(directory).resolve() / "sources" / "hosts"

    def _path(self, host: str) -> Path:
        if (not isinstance(host, str) or not _HOST.fullmatch(host) or host.startswith(".")
                or host.endswith(".") or ".." in host):
            raise InvalidTaskRecord("Invalid host name.")
        path = self.base / f"{host}.json"
        if path.resolve() != path:
            raise InvalidTaskRecord("Invalid linked host record reference.")
        return path

    @staticmethod
    def _check(host: str, record: object) -> dict:
        robots = record.get("robots") if isinstance(record, dict) else 0
        if (not isinstance(record, dict) or record.get("host") != host or set(record) - {"host", "robots", "last_request_at"}
                or not (robots is None or (isinstance(robots, dict) and isinstance(robots.get("body", ""), str)
                                           and len(robots.get("body", "").encode("utf-8")) <= ROBOTS_BODY_LIMIT))):
            raise InvalidTaskRecord("Invalid host record.")
        return record

    def get(self, host: str) -> dict | None:
        path = self._path(host)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (ValueError, RecursionError):
            raise InvalidTaskRecord("Invalid host record.") from None
        return self._check(host, record)

    def put(self, host: str, record: dict) -> None:
        path = self._path(host)
        record = self._check(host, {"robots": None, "last_request_at": None, **record, "host": host})
        path.parent.mkdir(parents=True, exist_ok=True)
        replace_bytes(path, (json.dumps(record, ensure_ascii=False) + "\n").encode("utf-8"))
