"""Phase 4: offline simulation provider (SIMULATION ONLY, never touches a real account).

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
"""

from __future__ import annotations

import json
import os
from collections import deque
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Mapping

from .contract import ExecutionProfile
from .interfaces import (
    FakeClock,
    QuotaFailureKind,
    QuotaReadFailure,
    QuotaReadResult,
    ResultStatus,
    TurnContext,
    TurnStatus,
    WorkloadFailure,
    WorkloadFailureKind,
    WorkloadResult,
)
from .store import dumps, iso, parse_dt
from .taskqueue import RetryPolicy
from .testing import FakeExecutor, FakeQuotaReader, FakeTurn
from .workloads import (
    ProfiledWorkload,
    SliceDef,
    WorkloadProfile,
    WorkloadRegistry,
    write_artifact,
)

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
        for k, v in _keys(d.get("usage_percent_by_workload", {}), "usage_percent_by_workload", set(_USAGE_KINDS)).items()}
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


# ----------------------------------------------------------------- workloads

SIM_KINDS = ("sim-notes", "sim-report")
_USAGE_KINDS = SIM_KINDS + ("window-kickstart",)  # kinds whose per-turn usage a scenario may set
SIM_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object", "additionalProperties": False, "required": ["topic"],
    "properties": {"topic": {"type": "string", "minLength": 1, "maxLength": 200},
                   "steps": {"type": "integer", "minimum": 1, "maximum": 10}},
}
_SIM_ESTIMATES = {
    "sim-notes": {"small": {"short": 100, "weekly": 50}, "large": {"short": 400, "weekly": 300}},
    "sim-report": {"small": {"short": 150, "weekly": 80}, "large": {"short": 600, "weekly": 500}},
}


def sim_default_slices(kind: str) -> dict[str, SliceDef]:
    return {name: SliceDef(name, dict(est), 600, f"Simulated {name} slice for {kind}")
            for name, est in _SIM_ESTIMATES[kind].items()}


def sim_profile(kind: str, *, workspace_root: str, artifact_root: str, execution: ExecutionProfile,
                slices: Mapping[str, SliceDef] | None = None) -> WorkloadProfile:
    return WorkloadProfile(
        kind=kind, version=1, input_schema=SIM_INPUT_SCHEMA, workspace_root=workspace_root,
        artifact_root=os.path.join(artifact_root, kind), sandbox="read-only", network=False, execution=execution,
        timeout_s=600.0, retry=RetryPolicy(), slices=dict(slices or sim_default_slices(kind)),
        catalog_revision="sim-1", repeat_safe=True)


class SimWorkload(ProfiledWorkload):
    """A deterministic workload for simulation: writes one artifact per task under its own root."""

    def details_schema(self, payload):  # not used: results are produced host-side
        return {"type": "object"}

    def resolve_workspace(self, task_id, payload):
        return self.profile.workspace_root

    def build_prompt(self, task_id, payload, slice_def, checkpoint):
        return f"[simulation] {self.kind} task {task_id}: {payload['topic']} ({slice_def.name})"

    def prepare_context(self, task_id, attempt_id, payload, slice_name, checkpoint):
        failure = self.validate_input(payload)
        if failure is not None:
            return failure
        slice_def = self.profile.slices.get(slice_name)
        if slice_def is None:
            return WorkloadFailure(WorkloadFailureKind.UNAUTHORIZED, f"slice {slice_name!r} is not in the catalog")
        settings = {**self.profile.turn_settings(None), "sim_workload": self.kind}
        return TurnContext(self.profile.workspace_root, self.build_prompt(task_id, payload, slice_def, checkpoint),
                           settings)

    def validate_result(self, task_id, attempt_id, payload, checkpoint, output):
        steps = payload.get("steps", 1)
        done = int(checkpoint.progress_marker.split("-")[1]) if checkpoint and checkpoint.progress_marker else 0
        done += 1
        if done < steps:
            return WorkloadResult(ResultStatus.CHECKPOINTED, f"simulated step {done}", progress_marker=f"step-{done}",
                                  remaining_work=f"{steps - done} more step(s)")
        directory = self.task_artifact_dir(task_id)
        if isinstance(directory, WorkloadFailure):
            return directory
        body = {"simulation": True, "workload": self.kind, "task_id": task_id, "topic": payload["topic"],
                "steps": steps}
        try:
            ref = write_artifact(self.profile.artifact_root, f"{task_id}/result.json",
                                 (json.dumps(body, indent=2, sort_keys=True) + "\n").encode())
        except (OSError, ValueError) as exc:
            return WorkloadFailure(WorkloadFailureKind.TRANSIENT, f"artifact write failed: {type(exc).__name__}", True)
        return WorkloadResult(ResultStatus.COMPLETED, "simulated result", artifacts=(ref,))


# ---------------------------------------------------------------- the provider


class ScenarioQuotaReader(FakeQuotaReader):
    """FakeQuotaReader that follows a scenario: scheduled resets and read-failure windows."""

    def __init__(self, clock: FakeClock, scenario: Mapping[str, Any], scope_id: str, mapping_revision: str) -> None:
        w = scenario["windows"]
        super().__init__(clock, scope_id, mapping_revision, short=Decimal(str(w["short"]["used_percent"])),
                         weekly=Decimal(str(w["weekly"]["used_percent"])))
        self.start = scenario["start"]
        self.scenario = scenario
        self.resets = {k: self.start + timedelta(seconds=w[k]["resets_in_s"]) for k in ("short", "weekly")}
        self.applied: set[int] = set()
        self.epoch_n = {"short": 1, "weekly": 1}
        for e in scenario["external_usage"]:
            self.add_usage(Decimal(str(e["percent"])), self.start + timedelta(seconds=e["at_s"]), tuple(e["windows"]))

    def _rel(self) -> float:
        return (self.clock.now() - self.start).total_seconds()

    def _apply_resets(self) -> None:
        for i, r in enumerate(self.scenario["resets"]):
            if i in self.applied or r["at_s"] > self._rel():
                continue
            self.applied.add(i)
            key = r["window"]
            at = self.start + timedelta(seconds=r["at_s"])
            self.events = [e for e in self.events if not (e[1] == key and e[0] <= self.clock.now())]
            self.base[key] = Decimal(str(r["used_percent"]))
            self.epoch_n[key] += 1
            self.epoch_tag[key] = f"e{self.epoch_n[key]}"
            self.resets[key] = at + timedelta(seconds=r["resets_in_s"])

    def _open_idle_short_window(self) -> None:
        """Idle model: usage after the short reset opens a fresh window starting at that usage."""
        if not self.scenario["idle_short_window"]:
            return
        for hook in self.pre_read:  # finished turns' usage must be visible before deciding whether a window opened
            hook()
        now = self.clock.now()
        if now < self.resets["short"]:
            return
        later = sorted(at for at, k, _ in self.events if k == "short" and self.resets["short"] < at <= now)
        if not later:
            return  # still idle: the reading keeps the expired reset (and the old usage)
        old = self.resets["short"]
        self.events = [e for e in self.events if not (e[1] == "short" and e[0] <= old)]
        self.base["short"] = Decimal(0)
        self.epoch_n["short"] += 1
        self.epoch_tag["short"] = f"e{self.epoch_n['short']}"
        self.resets["short"] = later[0] + timedelta(seconds=self.scenario["short_window_s"])

    def read(self, scope_id: str, mapping_revision: str) -> QuotaReadResult:
        self._apply_resets()
        self._open_idle_short_window()
        rel = self._rel()
        for f in self.scenario["read_failures"]:
            if f["from_s"] <= rel < f["until_s"]:
                self.read_count += 1
                now = self.clock.now()
                return QuotaReadFailure(QuotaFailureKind(f["kind"]), self.scope_id, now, now, detail="simulated")
        return super().read(scope_id, mapping_revision)

    # persistence
    def dump(self) -> dict[str, Any]:
        return {"base": {k: str(v) for k, v in self.base.items()},
                "events": [[iso(at), k, str(p)] for at, k, p in self.events],
                "resets": {k: iso(v) for k, v in self.resets.items()}, "epoch_tag": dict(self.epoch_tag),
                "epoch_n": dict(self.epoch_n), "read_count": self.read_count, "applied": sorted(self.applied)}

    def load(self, d: Mapping[str, Any]) -> None:
        self.base = {k: Decimal(v) for k, v in d["base"].items()}
        self.events = [(parse_dt(at), k, Decimal(p)) for at, k, p in d["events"]]
        self.resets = {k: parse_dt(v) for k, v in d["resets"].items()}
        self.epoch_tag, self.epoch_n = dict(d["epoch_tag"]), dict(d["epoch_n"])
        self.read_count, self.applied = d["read_count"], set(d["applied"])


class SimExecutor(FakeExecutor):
    """FakeExecutor whose usage per turn can depend on the workload kind (carried in the turn settings)."""

    def __init__(self, clock: FakeClock, quota: FakeQuotaReader, scenario: Mapping[str, Any]) -> None:
        super().__init__(clock, quota, turn_duration_s=scenario["turn_duration_s"],
                         usage_percent=Decimal(str(scenario["usage_percent"])),
                         reflection_delay_s=scenario["reflection_delay_s"])
        self.by_workload = {k: Decimal(str(v)) for k, v in scenario["usage_percent_by_workload"].items()}
        self.final_statuses = deque(TurnStatus(s) for s in scenario["turn_statuses"])
        self.turn_percent: dict[str, Decimal] = {}

    def dispatch(self, handle, request):
        result = super().dispatch(handle, request)
        pct = self.by_workload.get(request.settings.get("sim_workload", ""))
        if result.turn_id and pct is not None:
            self.turn_percent[result.turn_id] = pct
        return result

    def apply_usage(self) -> None:
        now = self.clock.now()
        for t in self.turns.values():
            if t.usage_applied:
                continue
            end = t.interrupted_at or t.finish_at
            if now >= end:
                t.usage_applied = True
                frac = Decimal(1) if t.interrupted_at is None else Decimal(
                    str(min(1.0, (end - t.started_at).total_seconds() / self.turn_duration_s)))
                self.quota.add_usage(self.turn_percent.get(t.turn_id, self.usage_percent) * frac,
                                     end + timedelta(seconds=self.reflection_delay_s))

    def dump(self) -> dict[str, Any]:
        return {"turns": {tid: {"attempt_id": t.attempt_id, "started_at": iso(t.started_at),
                                "finish_at": iso(t.finish_at), "final_status": t.final_status.value, "output": t.output,
                                "interrupted_at": iso(t.interrupted_at), "usage_applied": t.usage_applied}
                          for tid, t in self.turns.items()},
                "turn_percent": {k: str(v) for k, v in self.turn_percent.items()},
                "final_statuses": [s.value for s in self.final_statuses], "dispatch_count": self.dispatch_count}

    def load(self, d: Mapping[str, Any]) -> None:
        self.turns = {tid: FakeTurn(tid, t["attempt_id"], parse_dt(t["started_at"]), parse_dt(t["finish_at"]),
                                    TurnStatus(t["final_status"]), t["output"], parse_dt(t["interrupted_at"]),
                                    t["usage_applied"]) for tid, t in d["turns"].items()}
        self.turn_percent = {k: Decimal(v) for k, v in d["turn_percent"].items()}
        self.final_statuses = deque(TurnStatus(s) for s in d["final_statuses"])
        self.dispatch_count = d["dispatch_count"]


class SimProvider:
    """Clock + quota reader + executor for one simulated timeline, persisted in the state directory."""

    def __init__(self, state_dir: str, scenario: Mapping[str, Any], scope_id: str, mapping_revision: str, *,
                 persist: bool = True) -> None:
        self.path = os.path.join(state_dir, SIM_STATE_FILE)
        self.persist = persist
        self.scenario = scenario
        self.speed = scenario["speed"]
        saved = self._read_file()
        start = parse_dt(saved["now"]) if saved else scenario["start"]
        self.clock = FakeClock(start, saved["mono"] if saved else 1000.0)
        self.reader = ScenarioQuotaReader(self.clock, scenario, scope_id, mapping_revision)
        self.executor = SimExecutor(self.clock, self.reader, scenario)
        if saved:
            self.reader.load(saved["quota"])
            self.executor.load(saved["executor"])

    def _read_file(self) -> dict[str, Any] | None:
        try:
            with open(self.path, encoding="utf-8") as fh:
                return json.load(fh)
        except FileNotFoundError:
            return None

    def save(self) -> None:
        if not self.persist:
            return
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = f"{self.path}.tmp-{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(dumps({"simulation": True, "now": iso(self.clock.now()), "mono": self.clock.monotonic(),
                            "quota": self.reader.dump(), "executor": self.executor.dump()}))
        os.replace(tmp, self.path)

    @staticmethod
    def saved_now(state_dir: str) -> datetime | None:
        try:
            with open(os.path.join(state_dir, SIM_STATE_FILE), encoding="utf-8") as fh:
                return parse_dt(json.load(fh)["now"])
        except FileNotFoundError:
            return None


def sim_registry(kinds: list[str], *, workspace_roots: Mapping[str, str], artifact_root: str,
                 execution: ExecutionProfile, slices: Mapping[str, Mapping[str, SliceDef]] | None = None) -> WorkloadRegistry:
    reg = WorkloadRegistry()
    for kind in kinds:
        reg.register(SimWorkload(sim_profile(kind, workspace_root=workspace_roots[kind], artifact_root=artifact_root,
                                             execution=execution, slices=(slices or {}).get(kind))))
    return reg


__all__ = ["SimProvider", "SimWorkload", "SIM_KINDS", "SIM_LABEL", "ScenarioError", "load_scenario", "parse_scenario",
           "sim_default_slices", "sim_profile", "sim_registry"]
