"""The only place that builds Store, Worker, workload registry, App Server client, quota reader, executor and gate.

Entry points: `open_store`, `build_instance_registry`, `make_sim_provider`, `make_codex_provider`, `make_worker`,
`connect_app_server`, `fetch_identity`. Real and simulated providers are built here and nowhere else; the
contract gate itself stays in `codex.contract` / `codex.executor.check_live_gate` and is only called from here.
Public: make_worker, open_store, make_sim_provider, make_codex_provider, build_registry. The only builder of workers, clients and readers.
"""

from __future__ import annotations

import os
import random
import threading
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Sequence

from .. import __version__
from ..codex.appserver import AppServerClient
from ..codex.contract import ContractError, ContractStatus, DispatchGate, load_status
from ..codex.executor import CodexExecutor, ExecutorPolicy, GuardedClient, check_live_gate
from ..codex.quota import CODEX_MAPPING, CodexQuotaReader, check_identity
from ..codex.runtime import TransportFactory, binary_version, codex_schema_digest, spawn_app_server
from ..core.policy import KICKSTART_PROJECT, PolicyConfig
from ..core.store import Store
from ..core.taskqueue import RetryPolicy, TaskQueue
from ..core.worker import Worker, WorkerConfig
from ..interfaces import Clock, ExecutionProfile, QuotaReader, SystemClock
from ..sim.provider import SimProvider
from ..sim.scenario import load_scenario
from ..sim.workload import SimWorkload, sim_default_slices, sim_profile
from ..workloads.deepalpha_dev import DEV_KIND, DeepAlphaDevWorkload, RunResult, Runner, dev_profile, subprocess_runner
from ..workloads.document_synthesis import DOC_KIND, DocumentSynthesisWorkload, doc_profile
from ..workloads.kickstart import KickstartWorkload, kickstart_profile
from ..workloads.registry import SliceDef, WorkloadRegistry
from .config import SIM_WORKLOADS, InstanceConfig
from .estimates import Catalog, build_catalog, load_catalog, record_sample

DOC, DEV = DOC_KIND, DEV_KIND

__all__ = ["Provider", "RunResult", "build_instance_registry", "build_registry", "connect_app_server",
           "ensure_state_dir", "executor_policy_for", "fetch_identity", "make_codex_provider", "make_recorder",
           "make_sim_provider", "make_worker", "open_store", "stop_watcher", "worker_config_for"]


# ------------------------------------------------------------------ registry


def build_registry(*, document_root: str, artifact_root: str, worktree_root: str,
                   repositories: Mapping[str, str], execution: ExecutionProfile, runner: Runner = subprocess_runner,
                   doc_slices: Mapping[str, SliceDef] | None = None,
                   dev_slices: Mapping[str, SliceDef] | None = None,
                   retry: RetryPolicy | None = None, kickstart_root: str | None = None) -> WorkloadRegistry:
    """Both real workloads and the kickstart, registered under one registry (one queue/worker path)."""
    registry = WorkloadRegistry()
    registry.register(DocumentSynthesisWorkload(doc_profile(
        workspace_root=document_root, artifact_root=artifact_root, execution=execution, slices=doc_slices,
        retry=retry)))
    registry.register(DeepAlphaDevWorkload(dev_profile(
        worktree_root=worktree_root, artifact_root=artifact_root, execution=execution, slices=dev_slices,
        retry=retry),
        repositories=repositories, runner=runner))
    registry.register(KickstartWorkload(kickstart_profile(
        workspace_root=kickstart_root or os.path.join(os.path.dirname(os.path.abspath(worktree_root)),
                                                      "kickstart-workspace"),
        artifact_root=artifact_root, execution=execution)))
    return registry


def executor_policy_for(registry: WorkloadRegistry, *, allowed_commands: frozenset[str] = frozenset(),
                        **overrides: Any) -> ExecutorPolicy:
    """The executor may do no more than the union of the registered profiles."""
    profiles = registry.profiles()
    execs: list[ExecutionProfile] = []
    for p in profiles:
        if p.execution not in execs:
            execs.append(p.execution)
    roots = tuple(dict.fromkeys(p.workspace_root for p in profiles))
    sandboxes = tuple(dict.fromkeys(p.sandbox for p in profiles))
    return ExecutorPolicy(
        workspace_roots=roots, profiles=tuple(execs), allowed_sandboxes=sandboxes,
        allow_network=any(p.network for p in profiles),
        allowed_approval_policies=tuple(dict.fromkeys(p.approval_policy for p in profiles)),
        allowed_commands=allowed_commands, **overrides)


def worker_config_for(registry: WorkloadRegistry, base: WorkerConfig | None = None) -> WorkerConfig:
    """Turn timeout = the longest profile timeout (the worker has one deadline per turn)."""
    timeout = max(p.timeout_s for p in registry.profiles())
    return replace(base or WorkerConfig(), turn_timeout_s=timeout)


def build_instance_registry(cfg: InstanceConfig, *, retry: RetryPolicy | None = None) -> tuple[WorkloadRegistry, Catalog]:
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
            workspace_root=cfg.workspace_roots[DOC], artifact_root=art, execution=ex, slices=slices[(DOC, 1)],
            retry=retry)))
    if DEV in cfg.workloads:
        registry.register(DeepAlphaDevWorkload(
            dev_profile(worktree_root=cfg.workspace_roots[DEV], artifact_root=art, execution=ex,
                        slices=slices[(DEV, 1)], retry=retry),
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


# ------------------------------------------------------------------ providers


@dataclass
class Provider:
    clock: Clock
    reader: QuotaReader
    executor: Any | None
    sim: SimProvider | None = None
    client: AppServerClient | None = None
    gate_fn: Callable[[], DispatchGate] | None = None
    gate_detail_fn: Callable[[], tuple[DispatchGate, tuple[str, ...]]] | None = None  # (gate, waived reasons)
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


def connect_app_server(command: str, client_name: str, transport_factory: TransportFactory | None = None) -> AppServerClient:
    """Start `codex app-server` and complete the initialize handshake (the client is closed if that fails)."""
    client = AppServerClient(spawn_app_server(command, transport_factory))
    try:
        client.initialize(client_name, __version__)
    except BaseException:
        client.close()
        raise
    return client


def fetch_identity(command: str, *, transport_factory: TransportFactory | None = None,
                   client_name: str = "allowance-scheduler-live", scope_id: str = "default") -> Any:
    """`account/read` only (through the method allowlist): an AccountIdentity or a typed quota failure."""
    client = connect_app_server(command, client_name, transport_factory)
    try:
        account = GuardedClient(client).request("account/read", {"refreshToken": False}, 15.0)
    finally:
        client.close()
    clock = SystemClock()
    return check_identity(account, None, scope_id=scope_id, requested_at=clock.now(), received_at=clock.now())


def make_codex_provider(cfg: InstanceConfig, policy: PolicyConfig, registry: WorkloadRegistry, *, need_executor: bool,
                        clock: Clock | None = None, transport_factory: TransportFactory | None = None,
                        version_fn: Callable[[str], str] | None = None,
                        digest_fn: Callable[[str], str] | None = None,
                        waivable: Sequence[str] = (), client_name: str = "allowance-scheduler") -> Provider:
    """Real provider: App Server client, quota reader, executor and the live gate. `waivable` lists gate
    reasons a supervised run may waive (the supervised runner passes its three; everything else refuses)."""
    clock = clock or SystemClock()
    version_fn = version_fn or binary_version
    digest_fn = digest_fn or codex_schema_digest
    status: ContractStatus | None
    try:
        status = load_status(cfg.contract_status)  # type: ignore[arg-type]
        status_error = None
    except ContractError as exc:
        status, status_error = None, str(exc)
    assert cfg.codex_command is not None
    client = connect_app_server(cfg.codex_command, client_name, transport_factory)
    try:
        reader = CodexQuotaReader(client, CODEX_MAPPING, clock, pinned_fingerprint=cfg.identity_fingerprint)
        observed = {"version": version_fn(cfg.codex_command), "digest": digest_fn(cfg.codex_command)}
    except BaseException:
        client.close()
        raise

    def evaluate() -> tuple[DispatchGate, tuple[str, ...]]:
        if status is None:
            return DispatchGate(False, ("contract_status_invalid",)), ()
        observation = reader.read(policy.scope_id, CODEX_MAPPING.revision)
        gate = check_live_gate(status, client, cfg.execution, observed_version=observed["version"],
                               observed_schema_digest=observed["digest"], pinned_fingerprint=cfg.identity_fingerprint,
                               observation=observation, clock=clock, scope_id=policy.scope_id)
        if not waivable:
            return gate, ()
        waived = tuple(r for r in gate.reasons if r in waivable)
        remaining = tuple(r for r in gate.reasons if r not in waivable)
        return replace(gate, allowed=not remaining, reasons=remaining), waived

    def gate() -> DispatchGate:
        return evaluate()[0]

    executor = None
    if need_executor:
        def guard() -> str | None:
            g = gate()
            return None if g.allowed else ",".join(g.reasons)

        executor = CodexExecutor(client, executor_policy_for(registry), clock=clock, dispatch_guard=guard)
    return Provider(clock, reader, executor, client=client, gate_fn=gate, gate_detail_fn=evaluate,
                    notes={"contract_status_error": status_error})


# ---------------------------------------------------------------- store / worker


def ensure_state_dir(cfg: InstanceConfig) -> None:
    os.makedirs(cfg.state_dir, mode=0o700, exist_ok=True)


def open_store(cfg: InstanceConfig, *, readonly: bool = False) -> Store | None:
    """The instance database. Read-only access returns None when it does not exist yet."""
    if readonly:
        if not os.path.exists(cfg.db_path):
            return None
        return Store(cfg.db_path, readonly=True)
    ensure_state_dir(cfg)
    return Store(cfg.db_path)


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
                provider: Provider, catalog_revision: str, *, sleep: Callable[[float], None] | None = None,
                record_samples: bool = True) -> Worker:
    return Worker(store, policy.scope_id, policy, provider.reader, provider.executor, registry.as_mapping(),
                  provider.clock, settlement=cfg.settlement, rng=random.Random(), sleep=sleep,
                  worker_config=worker_config_for(registry),
                  on_resolved=make_recorder(store, cfg, catalog_revision) if record_samples else None)


def stop_watcher(db_path: str, scope_id: str, stop: threading.Event, clock: Clock) -> tuple[threading.Thread, dict[str, bool]]:
    """When `stop` is set, persist `scope.stopped` through a separate connection (so a running turn is interrupted)."""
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
