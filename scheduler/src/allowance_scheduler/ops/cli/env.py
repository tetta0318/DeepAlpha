"""Shared CLI context: the `Env` handed to every command, plus decision/step/policy helpers.

Depends on ops.wiring for anything that opens the store or builds providers.
Public: Env. May import every package; no other package imports ops.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from typing import Any

from ...core.policy import Decision
from ...core.store import Store
from ...core.worker import StepKind, StepResult
from ...interfaces import Clock, FakeClock, SystemClock
from ...sim.provider import SimProvider
from ...sim.scenario import load_scenario
from ..config import WINDOW_POLICY_ENV, WINDOW_POLICY_KEYS, InstanceConfig
from ..reasons import categories
from ..revisions import apply_policy, current_policy
from ..wake import wake
from ..wiring import open_store
from .output import Reporter


def decision_dict(d: Decision) -> dict[str, Any]:
    reasons = [r.value for r in d.reasons]
    return {"action": d.action.value, "reasons": reasons, "categories": categories(reasons),
            "blocking_windows": list(d.blocking_windows), "task_id": d.task_id, "slice": d.slice_name,
            "estimates_bp": dict(d.estimates_bp) if d.estimates_bp else None,
            "next_check_at": d.next_check_at.isoformat(), "policy_revision": d.policy_revision,
            "never_fit_task_ids": list(d.never_fit_task_ids), "kickstart": d.kickstart}


def window_settings(cfg: InstanceConfig, policy, pstate) -> dict[str, Any]:
    """Applied time-window settings with their origin (env | file | default; `persisted` for an older active revision)."""
    stale = bool(pstate and pstate.active_revision and pstate.active_revision != cfg.policy.revision)
    return {k: {"value": getattr(policy, k), "env": WINDOW_POLICY_ENV[k],
                "source": "persisted" if stale else cfg.policy_sources.get(k, "default")}
            for k in WINDOW_POLICY_KEYS}


def step_dict(r: StepResult, policy_revision: str) -> dict[str, Any]:
    task_reason = None
    reasons = list(r.reasons)
    if r.kind in (StepKind.RESOLVED, StepKind.RELEASED):  # free-text task transition reason, not a reason code
        task_reason, reasons = (reasons[0] if reasons else None), []
    out = {"event": "step", "kind": r.kind.value, "reasons": reasons, "categories": categories(reasons),
           "task_reason": task_reason,
           "task_id": r.task_id, "attempt_id": r.attempt_id, "task_state": r.task_state, "charged_bp": r.charged_bp,
           "next_check_at": r.next_check_at.isoformat() if r.next_check_at else None, "policy_revision": policy_revision}
    if r.decision is not None:
        out["decision"] = decision_dict(r.decision)
        out["blocking_windows"] = list(r.decision.blocking_windows)
    return out


@dataclass
class Env:
    args: argparse.Namespace
    cfg: InstanceConfig
    rep: Reporter
    kw: dict[str, Any]

    def readonly_clock(self) -> Clock:
        """Time for commands that never advance it: the persisted simulated time, an injected clock, or the system."""
        if self.cfg.simulation:
            saved = SimProvider.saved_now(self.cfg.state_dir)
            return FakeClock(saved or load_scenario(self.scenario_path)["start"])
        return self.kw.get("clock") or SystemClock()

    @property
    def scenario_path(self) -> str | None:
        return getattr(self.args, "fake_provider", None) or self.cfg.fake_scenario

    def open_store(self, *, readonly: bool = False) -> Store | None:
        return open_store(self.cfg, readonly=readonly)

    def init_store(self, clock: Clock) -> tuple[Store, str]:
        """Open for writing; a fresh instance persists the configured policy as its first revision."""
        store = self.open_store()
        assert store is not None
        state = current_policy(store)
        if state.scope_id is None:
            apply_policy(store, self.cfg.policy, clock.now(), actor="init", reason="initial")
            state = current_policy(store)
        assert state.scope_id is not None
        return store, state.scope_id

    def wake(self) -> None:
        wake(self.cfg.wake_path)


def policy_for_read(cfg: InstanceConfig, store: Store | None):
    state = current_policy(store) if store is not None else None
    if state is not None and state.active is not None:
        return state.active, state
    return cfg.policy, state


def add_common_flags(p: argparse.ArgumentParser, *, top: bool) -> None:
    """`--config`, `--json`, `--fake-provider`: given on the top-level parser, or after the command (then optional)."""
    d: dict[str, Any] = {} if top else {"default": argparse.SUPPRESS}
    p.add_argument("--config", metavar="PATH", help="instance configuration file (required)", **({"default": None} if top else d))
    p.add_argument("--json", action="store_true", help="machine-readable output", **({} if top else d))
    p.add_argument("--fake-provider", metavar="SCENARIO", help="SIMULATION: use the offline fake provider with this scenario",
                   **({"default": None} if top else d))
