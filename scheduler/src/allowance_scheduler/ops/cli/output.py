"""CLI output: exit codes, `CliError` and the `Reporter` (text or one JSON object per line).
Public: Reporter, CliError. May import every package; no other package imports ops.
"""

from __future__ import annotations

import json
from typing import Any, TextIO

from ...sim.scenario import SIM_LABEL

SCHEMA = 1
EXIT_OK, EXIT_FAIL, EXIT_USAGE, EXIT_REFUSED, EXIT_CONFLICT = 0, 1, 2, 3, 4


class CliError(Exception):
    def __init__(self, code: str, message: str, exit_code: int = EXIT_FAIL, **extra: Any) -> None:
        super().__init__(message)
        self.code, self.exit_code, self.extra = code, exit_code, extra


def _fmt(obj: Any, indent: int = 0, out: list[str] | None = None) -> list[str]:
    lines = [] if out is None else out
    pad = "  " * indent
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, (dict, list)) and v:
                lines.append(f"{pad}{k}:")
                _fmt(v, indent + 1, lines)
            else:
                lines.append(f"{pad}{k}: {json.dumps(v) if isinstance(v, (dict, list)) else v}")
    elif isinstance(obj, list):
        for item in obj:
            if isinstance(item, (dict, list)):
                lines.append(f"{pad}-")
                _fmt(item, indent + 1, lines)
            else:
                lines.append(f"{pad}- {item}")
    else:
        lines.append(f"{pad}{obj}")
    return lines


class Reporter:
    def __init__(self, command: str, as_json: bool, simulation: bool, out: TextIO, err: TextIO) -> None:
        self.command, self.as_json, self.simulation, self.out, self.err = command, as_json, simulation, out, err
        self._banner = False

    def _base(self, ok: bool) -> dict[str, Any]:
        base: dict[str, Any] = {"schema": SCHEMA, "command": self.command, "ok": ok, "simulation": self.simulation}
        if self.simulation:
            base["simulation_label"] = SIM_LABEL
        return base

    def _banner_once(self, stream: TextIO) -> None:
        if self.simulation and not self.as_json and not self._banner:
            print(f"*** {SIM_LABEL} ***", file=stream)
            self._banner = True

    def result(self, data: dict[str, Any], *, ok: bool = True, code: int = EXIT_OK) -> int:
        if self.as_json:
            print(json.dumps({**self._base(ok), **data}, sort_keys=True, default=str), file=self.out)
        else:
            self._banner_once(self.out)
            print("\n".join(_fmt(data)), file=self.out)
        self.out.flush()
        return code

    def event(self, data: dict[str, Any]) -> None:
        if self.as_json:
            print(json.dumps({**self._base(True), **data}, sort_keys=True, default=str), file=self.out)
        else:
            self._banner_once(self.out)
            name = data.get("event", "event")
            rest = {k: v for k, v in data.items() if k != "event"}
            print(f"[{name}] " + ", ".join(f"{k}={v}" for k, v in rest.items() if v not in (None, [], {})), file=self.out)
        self.out.flush()

    def error(self, code: str, message: str, exit_code: int, **extra: Any) -> int:
        if self.as_json:
            print(json.dumps({**self._base(False), "error": {"code": code, "message": message, **extra}},
                             sort_keys=True, default=str), file=self.out)
        else:
            self._banner_once(self.err)
            print(f"{self.command}: {code}: {message}", file=self.err)
        self.out.flush()
        return exit_code
