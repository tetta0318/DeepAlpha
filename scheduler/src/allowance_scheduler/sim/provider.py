"""Simulated clock, quota reader and executor with persisted state (the timeline behind `--fake-provider`).

Builds on fakes.py; the scenario format is in scenario.py. SIMULATION ONLY: nothing here talks to a real account.
Depends on interfaces and fakes only.
Public: SimProvider. Imports sim and interfaces only.
"""

from __future__ import annotations

import json
import os
from collections import deque
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Mapping

from ..interfaces import FakeClock, QuotaFailureKind, QuotaReadFailure, QuotaReadResult, TurnStatus, require_utc
from .fakes import FakeExecutor, FakeQuotaReader, FakeTurn

SIM_STATE_FILE = "sim_state.json"


def _iso(value: datetime | None) -> str | None:
    return None if value is None else require_utc(value).isoformat()


def _parse_dt(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _dumps(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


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
                "events": [[_iso(at), k, str(p)] for at, k, p in self.events],
                "resets": {k: _iso(v) for k, v in self.resets.items()}, "epoch_tag": dict(self.epoch_tag),
                "epoch_n": dict(self.epoch_n), "read_count": self.read_count, "applied": sorted(self.applied)}

    def load(self, d: Mapping[str, Any]) -> None:
        self.base = {k: Decimal(v) for k, v in d["base"].items()}
        self.events = [(_parse_dt(at), k, Decimal(p)) for at, k, p in d["events"]]
        self.resets = {k: _parse_dt(v) for k, v in d["resets"].items()}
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
        return {"turns": {tid: {"attempt_id": t.attempt_id, "started_at": _iso(t.started_at),
                                "finish_at": _iso(t.finish_at), "final_status": t.final_status.value, "output": t.output,
                                "interrupted_at": _iso(t.interrupted_at), "usage_applied": t.usage_applied}
                          for tid, t in self.turns.items()},
                "turn_percent": {k: str(v) for k, v in self.turn_percent.items()},
                "final_statuses": [s.value for s in self.final_statuses], "dispatch_count": self.dispatch_count}

    def load(self, d: Mapping[str, Any]) -> None:
        self.turns = {tid: FakeTurn(tid, t["attempt_id"], _parse_dt(t["started_at"]), _parse_dt(t["finish_at"]),
                                    TurnStatus(t["final_status"]), t["output"], _parse_dt(t["interrupted_at"]),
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
        start = _parse_dt(saved["now"]) if saved else scenario["start"]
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
            fh.write(_dumps({"simulation": True, "now": _iso(self.clock.now()), "mono": self.clock.monotonic(),
                            "quota": self.reader.dump(), "executor": self.executor.dump()}))
        os.replace(tmp, self.path)

    @staticmethod
    def saved_now(state_dir: str) -> datetime | None:
        try:
            with open(os.path.join(state_dir, SIM_STATE_FILE), encoding="utf-8") as fh:
                return _parse_dt(json.load(fh)["now"])
        except FileNotFoundError:
            return None
