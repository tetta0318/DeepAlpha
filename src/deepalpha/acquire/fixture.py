"""Serve manifest responses and maintain a process-shared UTC fixture clock."""
import fcntl
import json
import os
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

from .transport import TransportError, TransportResponse


class VirtualClock:
    def __init__(self, manifest_path):
        path = Path(manifest_path)
        self.path = path.with_name("clock.json")
        self.start = json.loads(path.read_text(encoding="utf-8"))["start"]

    def advance(self, seconds):
        with self.path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            value = json.loads(self.path.read_text()) if self.path.exists() else self.start
            current = datetime.fromisoformat(value.replace("Z", "+00:00"))
            current += timedelta(seconds=seconds)
            if seconds or not self.path.exists():
                with tempfile.NamedTemporaryFile(mode="w", dir=self.path.parent, delete=False) as out:
                    json.dump(current.isoformat(), out)
                os.replace(out.name, self.path)
            return current

    def now(self):
        return self.advance(0)

    def sleep(self, seconds):
        self.advance(seconds)


class FixtureTransport:
    def __init__(self, manifest_path):
        self.path = Path(manifest_path)
        self.responses = json.loads(self.path.read_text(encoding="utf-8"))["responses"]
        self.clock = VirtualClock(self.path)

    def get(self, url, headers, *, timeout, deadline, max_bytes):
        with self.path.with_name("web-calls.jsonl").open("a", encoding="utf-8") as out:
            out.write(json.dumps({"url": url, "headers": headers}) + "\n")
        self.clock.sleep(0.1)
        if time.monotonic() >= deadline:
            raise TransportError("acquire_timeout")
        row = self.responses.get(url)
        if row is None or row.get("error"):
            raise TransportError(row["error"] if row else "acquire_connection_error")
        if "body_file" in row:
            with (self.path.parent / row["body_file"]).open("rb") as inp:
                data = inp.read(max_bytes + 1)
        else:
            data = row.get("body_text", "")[:max_bytes + 1].encode("utf-8")
        return TransportResponse(row["status"], {k.lower(): v for k, v in row["headers"].items()},
                                 data[:max_bytes], len(data) > max_bytes)
