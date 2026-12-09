"""Simulation scenario file: schema, parsing and defaults (SIMULATION ONLY; see provider.py for the timeline).

`--fake-provider scenario.json` (or `provider: "fake"` in the configuration) wires the testing fakes
(`FakeQuotaReader`, `FakeExecutor`) behind the same worker, queue and store as live operation, so the
whole CLI can be exercised offline. Everything produced this way is labelled `simulation`.

The simulated clock and provider state persist in `<state_dir>/sim_state.json`, so separate CLI
invocations (and restarts) continue one timeline. A scenario is a JSON object (all keys optional):

    start                 ISO instant (default 2026-12-10T03:00:00+00:00, Thursday noon in Tokyo)
    speed                 simulated seconds per real second while waiting (default 600)
    turn_duration_s       simulated duration of every turn (default 30)
    usage_percent         percent of every window one turn consumes (default 1)
    usage_percent_by_workload   {"sim-notes": 2, ...} overrides per workload kind
    reflection_delay_s    delay before a finished turn's usage becomes visible (default 0)
    idle_short_window     true: when the short window expires it stays idle (the reading keeps the expired
                          resetsAt) until the next usage, which opens a new window of short_window_s
                          seconds (default false: the reading is simply never renewed)
    short_window_s        length of a window opened after idle (default 18000)
    windows               {"short": {"used_percent": 0, "resets_in_s": 10800}, "weekly": {...}}; "idle": true
                          starts a window already expired (the reading carries a past resetsAt)
    external_usage        [{"at_s": 100, "percent": 40, "windows": ["short"]}]  (manual use)
    resets                [{"at_s": 600, "window": "short", "used_percent": 0, "resets_in_s": 18000}]
    read_failures         [{"from_s": 0, "until_s": 60, "kind": "invalid_value"}]
    turn_statuses         ["completed", "failed", ...] consumed by successive turns
Public: load_scenario, parse_scenario. Imports only the stdlib.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Any

from ..interfaces import QuotaFailureKind

SIM_KINDS = ("sim-notes", "sim-report")
USAGE_KINDS = SIM_KINDS + ("window-kickstart",)  # kinds whose per-turn usage a scenario may set
SIM_START = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)
SIM_STATE_FILE = "sim_state.json"
SIM_LABEL = "SIMULATION: fake provider, no real account, no real turns"


class ScenarioError(ValueError):
    pass


def _keys(d: Any, where: str, allowed: set[str]) -> dict[str, Any]:
    if not isinstance(d, dict):
        raise ScenarioError(f"{where} must be an object")
    unknown = sorted(set(d) - allowed)
    if unknown:
        raise ScenarioError(f"{where}: unknown keys {unknown}")
    return d


def _num(v: Any, where: str, *, minimum: float = 0.0) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v < minimum:
        raise ScenarioError(f"{where} must be a number >= {minimum}")
    return float(v)


def parse_scenario(data: Any) -> dict[str, Any]:
    d = _keys(data, "scenario", {"start", "speed", "turn_duration_s", "usage_percent", "usage_percent_by_workload",
                                 "reflection_delay_s", "windows", "external_usage", "resets", "read_failures",
                                 "turn_statuses", "idle_short_window", "short_window_s"})
    out: dict[str, Any] = {"start": SIM_START, "speed": 600.0, "turn_duration_s": 30.0, "usage_percent": 1.0,
                           "usage_percent_by_workload": {}, "reflection_delay_s": 0.0,
                           "windows": {"short": {"used_percent": 0, "resets_in_s": 10800},
                                       "weekly": {"used_percent": 0, "resets_in_s": 432000}},
                           "external_usage": [], "resets": [], "read_failures": [], "turn_statuses": []}
    if "start" in d:
        try:
            start = datetime.fromisoformat(d["start"])
        except (TypeError, ValueError) as exc:
            raise ScenarioError("start must be an ISO-8601 instant") from exc
        if start.tzinfo is None:
            raise ScenarioError("start needs a UTC offset")
        out["start"] = start.astimezone(timezone.utc)
    out["speed"] = _num(d.get("speed", 600.0), "speed", minimum=1.0)
    out["turn_duration_s"] = _num(d.get("turn_duration_s", 30.0), "turn_duration_s", minimum=0.001)
    out["usage_percent"] = _num(d.get("usage_percent", 1), "usage_percent")
    out["reflection_delay_s"] = _num(d.get("reflection_delay_s", 0), "reflection_delay_s")
    idle = d.get("idle_short_window", False)
    if not isinstance(idle, bool):
        raise ScenarioError("idle_short_window must be a boolean")
    out["idle_short_window"] = idle
    out["short_window_s"] = _num(d.get("short_window_s", 18000), "short_window_s", minimum=1)
    out["usage_percent_by_workload"] = {
        k: _num(v, f"usage_percent_by_workload.{k}")
        for k, v in _keys(d.get("usage_percent_by_workload", {}), "usage_percent_by_workload", set(USAGE_KINDS)).items()}
    wins = _keys(d.get("windows", out["windows"]), "windows", {"short", "weekly"})
    out["windows"] = {}
    for k in ("short", "weekly"):
        w = _keys(wins.get(k, {}), f"windows.{k}", {"used_percent", "resets_in_s", "idle"})
        default = {"short": 10800, "weekly": 432000}[k]
        if not isinstance(w.get("idle", False), bool):
            raise ScenarioError(f"windows.{k}.idle must be a boolean")
        resets_in = -60.0 if w.get("idle") else _num(w.get("resets_in_s", default), f"windows.{k}.resets_in_s", minimum=1)
        out["windows"][k] = {"used_percent": _num(w.get("used_percent", 0), f"windows.{k}.used_percent"),
                             "resets_in_s": resets_in}
    out["external_usage"] = []
    for i, e in enumerate(d.get("external_usage", [])):
        e = _keys(e, f"external_usage[{i}]", {"at_s", "percent", "windows"})
        names = e.get("windows", ["short", "weekly"])
        if not isinstance(names, list) or not set(names) <= {"short", "weekly"} or not names:
            raise ScenarioError(f"external_usage[{i}].windows must be a list of short/weekly")
        out["external_usage"].append({"at_s": _num(e.get("at_s"), f"external_usage[{i}].at_s"),
                                      "percent": _num(e.get("percent"), f"external_usage[{i}].percent"), "windows": names})
    out["resets"] = []
    for i, r in enumerate(d.get("resets", [])):
        r = _keys(r, f"resets[{i}]", {"at_s", "window", "used_percent", "resets_in_s"})
        if r.get("window") not in ("short", "weekly"):
            raise ScenarioError(f"resets[{i}].window must be short or weekly")
        out["resets"].append({"at_s": _num(r.get("at_s"), f"resets[{i}].at_s"), "window": r["window"],
                              "used_percent": _num(r.get("used_percent", 0), f"resets[{i}].used_percent"),
                              "resets_in_s": _num(r.get("resets_in_s"), f"resets[{i}].resets_in_s", minimum=1)})
    out["resets"].sort(key=lambda r: r["at_s"])
    out["read_failures"] = []
    for i, f in enumerate(d.get("read_failures", [])):
        f = _keys(f, f"read_failures[{i}]", {"from_s", "until_s", "kind"})
        try:
            QuotaFailureKind(f.get("kind", "invalid_value"))
        except ValueError as exc:
            raise ScenarioError(f"read_failures[{i}].kind is not a quota failure kind") from exc
        out["read_failures"].append({"from_s": _num(f.get("from_s"), f"read_failures[{i}].from_s"),
                                     "until_s": _num(f.get("until_s"), f"read_failures[{i}].until_s"),
                                     "kind": f.get("kind", "invalid_value")})
    statuses = d.get("turn_statuses", [])
    if not isinstance(statuses, list):
        raise ScenarioError("turn_statuses must be a list")
    for s in statuses:
        if s not in ("completed", "failed", "interrupted"):
            raise ScenarioError("turn_statuses entries must be completed, failed or interrupted")
    out["turn_statuses"] = list(statuses)
    return out


def load_scenario(path: str | None) -> dict[str, Any]:
    if path is None:
        return parse_scenario({})
    try:
        with open(path, encoding="utf-8") as fh:
            return parse_scenario(json.load(fh))
    except OSError as exc:
        raise ScenarioError(f"cannot read scenario {path!r}: {exc.strerror}") from exc
    except json.JSONDecodeError as exc:
        raise ScenarioError(f"scenario is not valid JSON: {exc.msg}") from exc
