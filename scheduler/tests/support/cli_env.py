"""Shared harness for Phase 4 tests: a simulated instance on disk driven through the CLI."""

from __future__ import annotations

import io
import json
import sqlite3
from pathlib import Path
from typing import Any

from allowance_scheduler.ops.cli import main as cli_main

FINGERPRINT = "f" * 64


def policy_json(**over: Any) -> dict[str, Any]:
    base = {"revision": "p1", "timezone": "Asia/Tokyo", "allowed_days": [0, 1, 2, 3, 4, 5, 6],
            "reserves_bp": {"short": 1000, "weekly": 1000}, "daily_cap_bp": None, "weekly_window_key": "weekly",
            "scope_id": "default", "mapping_revision": "sim-1"}
    base.update(over)
    return base


def config_json(**over: Any) -> dict[str, Any]:
    base = {
        "config_version": 1, "provider": "fake",
        "paths": {"state_dir": "state", "artifact_root": "artifacts"},
        "policy": policy_json(),
        "settlement": {"deadline_s": 10, "poll_interval_s": 5},
        "workloads": ["sim-notes", "sim-report"],
        "execution_profile": {"model": "gpt-sim", "effort": "medium", "service_tier": "default"},
    }
    base.update(over)
    return base


def write_instance(root: Path, *, scenario: dict | None = None, policy: dict | None = None, name: str = "scheduler.json",
                   **over: Any) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    cfg = config_json(**over)
    if policy is not None:
        cfg["policy"] = policy_json(**policy)
    if scenario is not None:
        (root / "scenario.json").write_text(json.dumps(scenario))
        cfg["fake_scenario"] = "scenario.json"
    path = root / name
    path.write_text(json.dumps(cfg))
    return path


def task_json(root: Path, name: str, *, kind: str = "sim-notes", project: str = "proj", key: str | None = None,
              slices=("small",), steps: int | None = None, priority: int = 0, topic: str = "topic", **extra: Any) -> Path:
    payload: dict[str, Any] = {"topic": topic}
    if steps is not None:
        payload["steps"] = steps
    body = {"schema_version": 1, "project_id": project, "idempotency_key": key or name,
            "workload": {"kind": kind, "version": 1}, "priority": priority, "slices": list(slices),
            "payload": payload, **extra}
    path = root / f"{name}.json"
    path.write_text(json.dumps(body))
    return path


class Cli:
    """Runs the CLI in-process and parses `--json` output."""

    def __init__(self, config: Path) -> None:
        self.config = config

    def raw(self, *argv: str, **kw: Any) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        code = cli_main(["--config", str(self.config), *argv], out=out, err=err, install_signals=False, **kw)
        return code, out.getvalue(), err.getvalue()

    def json(self, *argv: str, **kw: Any) -> tuple[int, dict[str, Any]]:
        code, out, err = self.raw("--json", *argv, **kw)
        lines = [json.loads(line) for line in out.splitlines() if line.strip()]
        assert lines, f"no JSON output (stderr={err!r})"
        return code, lines[-1]

    def events(self, *argv: str, **kw: Any) -> tuple[int, list[dict[str, Any]]]:
        code, out, err = self.raw("--json", *argv, **kw)
        return code, [json.loads(line) for line in out.splitlines() if line.strip()]


def snapshot(db: Path) -> dict[str, list[tuple]]:
    """Every row of every table, for non-mutation assertions."""
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in tables}
    finally:
        conn.close()
