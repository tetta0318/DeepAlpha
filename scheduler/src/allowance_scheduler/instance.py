"""Phase 4: wiring of one configured instance (registry with the estimate catalog, providers, worker).

Shared by the CLI. Live execution reuses `live.py` (`MAPPING`, `_spawn`, version and schema probes)
and the same `check_live_gate`; the gate logic is not duplicated here.
"""

from __future__ import annotations

import os
import random
import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from . import __version__
from .appserver import AppServerClient
from .codex_executor import CodexExecutor, check_live_gate
from .codex_quota import CodexQuotaReader
from .config import SIM_WORKLOADS, InstanceConfig
from .contract import ContractError, ContractStatus, DispatchGate, load_status
from .estimates import Catalog, build_catalog, load_catalog, record_sample
from .interfaces import Clock, QuotaReader, SystemClock
from .policy import KICKSTART_PROJECT, PolicyConfig
from .simulation import SimProvider, SimWorkload, load_scenario, sim_default_slices, sim_profile
from .store import Store
from .worker import Worker
from .workload_impls import (
    DeepAlphaDevWorkload,
    DocumentSynthesisWorkload,
    KickstartWorkload,
    dev_profile,
    doc_profile,
    executor_policy_for,
    kickstart_profile,
    subprocess_runner,
    worker_config_for,
)
from .workloads import SliceDef, WorkloadRegistry

DOC, DEV = "document-synthesis", "deepalpha-dev"


def build_instance_registry(cfg: InstanceConfig) -> tuple[WorkloadRegistry, Catalog]:
    """Registry of the enabled profiles, with slice estimates taken from the effective catalog."""
    ex, art = cfg.execution, cfg.artifact_root
    defaults: dict[tuple[str, int], Mapping[str, SliceDef]] = {}
    if DOC in cfg.workloads:
        defaults[(DOC, 1)] = doc_profile(workspace_root=cfg.workspace_roots[DOC], artifact_root=art, execution=ex).slices
    if DEV in cfg.workloads:
        defaults[(DEV, 1)] = dev_profile(worktree_root=cfg.workspace_roots[DEV], artifact_root=art, execution=ex).slices
    for kind in cfg.workloads:
        if kind in SIM_WORKLOADS:
            defaults[(kind, 1)] = sim_default_slices(kind)
    supplied = load_catalog(cfg.estimate_catalog) if cfg.estimate_catalog else None
    catalog, slices = build_catalog(defaults, cfg.policy.mapping_revision, cfg.execution_label,
                                    cfg.policy.window_keys, supplied)
    registry = WorkloadRegistry()
    if DOC in cfg.workloads:
        registry.register(DocumentSynthesisWorkload(doc_profile(
            workspace_root=cfg.workspace_roots[DOC], artifact_root=art, execution=ex, slices=slices[(DOC, 1)])))
    if DEV in cfg.workloads:
        registry.register(DeepAlphaDevWorkload(
            dev_profile(worktree_root=cfg.workspace_roots[DEV], artifact_root=art, execution=ex, slices=slices[(DEV, 1)]),
            repositories=cfg.repositories, runner=subprocess_runner))
    for kind in cfg.workloads:
        if kind in SIM_WORKLOADS:
            registry.register(SimWorkload(sim_profile(
                kind, workspace_root=cfg.workspace_root(kind), artifact_root=art, execution=ex, slices=slices[(kind, 1)])))
    # internal-only, fixed estimates: not part of the estimate catalog and never submittable
    registry.register(KickstartWorkload(
        kickstart_profile(workspace_root=os.path.join(cfg.state_dir, "kickstart-workspace"), artifact_root=art,
                          execution=ex), simulation=cfg.simulation))
    return registry, catalog


@dataclass
class Provider:
    clock: Clock
    reader: QuotaReader
    executor: Any | None
    sim: SimProvider | None = None
    client: AppServerClient | None = None
    gate_fn: Callable[[], DispatchGate] | None = None
    notes: dict[str, Any] = field(default_factory=dict)

    def close(self) -> None:
        if self.client is not None:
            self.client.close()

    def save(self) -> None:
        if self.sim is not None:
            self.sim.save()


def make_sim_provider(cfg: InstanceConfig, policy: PolicyConfig, scenario_path: str | None, *, persist: bool,
                      need_executor: bool = True) -> Provider:
    scenario = load_scenario(scenario_path or cfg.fake_scenario)
    sim = SimProvider(cfg.state_dir, scenario, policy.scope_id, policy.mapping_revision, persist=persist)
    return Provider(sim.clock, sim.reader, sim.executor if need_executor else None, sim=sim)


def make_codex_provider(cfg: InstanceConfig, policy: PolicyConfig, registry: WorkloadRegistry, *, need_executor: bool,
                        clock: Clock | None = None, transport_factory: Any = None,
                        version_fn: Callable[[str], str] | None = None,
                        digest_fn: Callable[[str], str] | None = None) -> Provider:
    from . import live  # reuse the supervised runner's wiring: mapping, spawn, probes

    clock = clock or SystemClock()
    version_fn = version_fn or live._codex_version
    digest_fn = digest_fn or live._codex_schema_digest
    status: ContractStatus | None
    try:
        status = load_status(cfg.contract_status)  # type: ignore[arg-type]
        status_error = None
    except ContractError as exc:
        status, status_error = None, str(exc)
    assert cfg.codex_command is not None
    client = AppServerClient(live._spawn(cfg.codex_command, transport_factory))
    try:
        client.initialize("allowance-scheduler", __version__)
        reader = CodexQuotaReader(client, live.MAPPING, clock, pinned_fingerprint=cfg.identity_fingerprint)
        observed = {"version": version_fn(cfg.codex_command), "digest": digest_fn(cfg.codex_command)}
    except BaseException:
        client.close()
        raise

    def gate() -> DispatchGate:
        if status is None:
            return DispatchGate(False, ("contract_status_invalid",))
        observation = reader.read(policy.scope_id, live.MAPPING.revision)
        return check_live_gate(status, client, cfg.execution, observed_version=observed["version"],
                               observed_schema_digest=observed["digest"], pinned_fingerprint=cfg.identity_fingerprint,
                               observation=observation, clock=clock, scope_id=policy.scope_id)

    executor = None
    if need_executor:
        def guard() -> str | None:
            g = gate()
            return None if g.allowed else ",".join(g.reasons)

        executor = CodexExecutor(client, executor_policy_for(registry), clock=clock, dispatch_guard=guard)
    return Provider(clock, reader, executor, client=client, gate_fn=gate,
                    notes={"contract_status_error": status_error})


def make_recorder(store: Store, cfg: InstanceConfig, catalog_revision: str) -> Callable[[str], None]:
    def record(attempt_id: str) -> None:
        owner = store.one("SELECT t.project_id FROM attempt a JOIN task t ON t.task_id=a.task_id WHERE a.attempt_id=?",
                          (attempt_id,))
        if owner is not None and owner.project_id == KICKSTART_PROJECT:
            return  # fixed-estimate internal turns do not feed the estimate catalog
        record_sample(store, attempt_id, quota_mapping=cfg.policy.mapping_revision,
                      execution_profile=cfg.execution_label, catalog_revision=catalog_revision,
                      window_key=cfg.policy.weekly_window_key)
    return record


def make_worker(store: Store, cfg: InstanceConfig, policy: PolicyConfig, registry: WorkloadRegistry,
                provider: Provider, catalog_revision: str, *, sleep: Callable[[float], None] | None = None) -> Worker:
    return Worker(store, policy.scope_id, policy, provider.reader, provider.executor, registry.as_mapping(),
                  provider.clock, settlement=cfg.settlement, rng=random.Random(), sleep=sleep,
                  worker_config=worker_config_for(registry), on_resolved=make_recorder(store, cfg, catalog_revision))


def ensure_state_dir(cfg: InstanceConfig) -> None:
    os.makedirs(cfg.state_dir, mode=0o700, exist_ok=True)


def stop_watcher(db_path: str, scope_id: str, stop: threading.Event, clock: Clock) -> tuple[threading.Thread, dict[str, bool]]:
    """When `stop` is set, persist `scope.stopped` through a separate connection (so a running turn is interrupted)."""
    from .taskqueue import TaskQueue

    flag = {"set": False}

    def run() -> None:
        stop.wait()
        if flag.get("disarmed"):
            return
        s = Store(db_path)
        try:
            TaskQueue(s, clock).set_stopped(scope_id, True, "operator", "shutdown requested")
            flag["set"] = True
        finally:
            s.close()

    t = threading.Thread(target=run, daemon=True, name="stop-watcher")
    t.start()
    return t, flag


__all__ = ["Provider", "build_instance_registry", "make_sim_provider", "make_codex_provider", "make_worker",
           "ensure_state_dir", "stop_watcher"]
