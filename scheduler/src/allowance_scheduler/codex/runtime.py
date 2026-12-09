"""The one place that launches Codex: App Server spawn, `codex --version` and schema generation and digest.

Entry points: `spawn_app_server`, `binary_version`, `generate_schema`, `codex_schema_digest`, `schema_digest`.
Depends on `appserver` only.
Public: spawn_app_server, binary_version, generate_schema, schema_digest. Imports only the stdlib.
"""

from __future__ import annotations

import hashlib
import shlex
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Callable, Sequence

from .appserver import SubprocessTransport

APP_SERVER_ARGS = ["app-server", "--listen", "stdio://"]

TransportFactory = Callable[[Sequence[str]], Any]


def split_command(command: str) -> list[str]:
    """The Codex executable as an argv prefix (for example `codex`); nothing is guessed from PATH."""
    return shlex.split(command)


def spawn_app_server(command: str, factory: TransportFactory | None = None) -> Any:
    """Transport to a `codex app-server` over stdio. `factory` (tests) replaces the real subprocess."""
    argv = [*split_command(command), *APP_SERVER_ARGS]
    return factory(argv) if factory is not None else SubprocessTransport(argv)


def run_codex(command: str, args: Sequence[str], timeout: float = 60.0) -> subprocess.CompletedProcess[str]:
    return subprocess.run([*split_command(command), *args], capture_output=True, text=True, timeout=timeout,
                          check=False)


def binary_version(command: str) -> str:
    """Output of `codex --version`, stripped."""
    return run_codex(command, ["--version"]).stdout.strip()


def generate_schema(command: str, out_dir: str) -> subprocess.CompletedProcess[str]:
    """`codex app-server generate-json-schema --out out_dir` (the caller checks `returncode`)."""
    return run_codex(command, ["app-server", "generate-json-schema", "--out", out_dir], timeout=180)


def schema_digest(directory: str | Path) -> tuple[str, int]:
    """Deterministic digest over relative paths and file bytes. Returns (hex, file count)."""
    root = Path(directory)
    files = sorted(p for p in root.rglob("*") if p.is_file())
    outer = hashlib.sha256()
    for path in files:
        rel = path.relative_to(root).as_posix()
        outer.update(rel.encode("utf-8") + b"\0" + hashlib.sha256(path.read_bytes()).hexdigest().encode() + b"\n")
    return outer.hexdigest(), len(files)


def codex_schema_digest(command: str) -> str:
    """Generate the schema into a temporary directory and return its digest (raises when generation fails)."""
    with tempfile.TemporaryDirectory(prefix="codex-schema-") as tmp:
        generate_schema(command, tmp).check_returncode()
        return schema_digest(tmp)[0]
