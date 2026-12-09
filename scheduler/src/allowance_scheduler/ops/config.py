"""Phase 4: instance configuration (one JSON file, explicit paths, strict validation).

Rules
- Every key is checked: unknown keys, wrong types and missing required keys are errors.
- Relative paths are resolved against the directory that contains the configuration file, never
  against the working directory. `~` and environment variables are not expanded.
- `state_dir` (database, lock, wake file), `artifact_root` and every workspace root must be
  distinct, non-nested directories, so a task-writable root never contains the database.
- `provider` is `"codex"` (live) or `"fake"` (offline simulation); the CLI flag `--fake-provider`
  overrides it. Simulation-only workloads (`sim-*`) are accepted only with the fake provider.
Public: load_config, parse_config, InstanceConfig. Imports core and interfaces; never codex or sim.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from ..codex.quota import CODEX_MAPPING
from ..core.policy import PolicyConfig
from ..interfaces import ExecutionProfile
from ..core.settlement import SettlementConfig

CONFIG_VERSION = 1
REAL_WORKLOADS = ("document-synthesis", "deepalpha-dev")
SIM_WORKLOADS = ("sim-notes", "sim-report")
PROVIDERS = ("codex", "fake")
CODEX_MAPPING_REVISION = CODEX_MAPPING.revision  # checked again at run time
WINDOW_KEYS = ("short", "weekly")


class ConfigError(ValueError):
    """The configuration file is missing, malformed or inconsistent."""


def _check_keys(data: Any, where: str, required: set[str], optional: set[str] = frozenset()) -> Mapping[str, Any]:  # type: ignore[assignment]
    if not isinstance(data, dict):
        raise ConfigError(f"{where} must be an object")
    unknown = sorted(set(data) - required - set(optional))
    if unknown:
        raise ConfigError(f"{where}: unknown keys {unknown}")
    missing = sorted(required - set(data))
    if missing:
        raise ConfigError(f"{where}: missing keys {missing}")
    return data


def _str(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip() or "\x00" in value:
        raise ConfigError(f"{where} must be a non-empty string")
    return value


def _bool(value: Any, where: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{where} must be a boolean")
    return value


def _number(value: Any, where: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where} must be a number")
    return value


# ----------------------------------------------------------------- policy codec

_POLICY_REQUIRED = {"revision", "timezone", "allowed_days", "reserves_bp", "scope_id", "mapping_revision"}
_POLICY_OPTIONAL = {"daily_cap_bp", "weekly_window_key", "idle_rule_verified", "snapshot_max_age_s", "idle_poll_s",
                    "active_monitor_interval_s", "max_capacity_recheck_s", "backoff_base_s", "backoff_cap_s",
                    "run_before_weekly_reset_hours", "short_tail_minutes", "short_reset_margin_s", "kickstart",
                    "kickstart_max_short_bp", "kickstart_retry_after_s", "kickstart_max_attempts"}
_POLICY_FLOATS = ("snapshot_max_age_s", "idle_poll_s", "active_monitor_interval_s", "max_capacity_recheck_s",
                  "backoff_base_s", "backoff_cap_s")


# Time-window settings: file key -> environment override. They are not guarded keys (no migrate-policy).
WINDOW_POLICY_KEYS = ("run_before_weekly_reset_hours", "short_tail_minutes", "kickstart", "kickstart_max_short_bp",
                      "short_reset_margin_s", "kickstart_retry_after_s", "kickstart_max_attempts")
WINDOW_POLICY_ENV = {
    "run_before_weekly_reset_hours": "SCHED_RUN_BEFORE_WEEKLY_RESET_HOURS",
    "short_tail_minutes": "SCHED_SHORT_TAIL_MINUTES",
    "kickstart": "SCHED_KICKSTART",
    "kickstart_max_short_bp": "SCHED_KICKSTART_MAX_SHORT_BP",
    "short_reset_margin_s": "SCHED_SHORT_RESET_MARGIN_S",
    "kickstart_retry_after_s": "SCHED_KICKSTART_RETRY_AFTER_S",
    "kickstart_max_attempts": "SCHED_KICKSTART_MAX_ATTEMPTS",
}
_WINDOW_DEFAULTS = {"run_before_weekly_reset_hours": None, "short_tail_minutes": None, "kickstart": False,
                    "kickstart_max_short_bp": 300, "short_reset_margin_s": 60.0,
                    "kickstart_retry_after_s": 900, "kickstart_max_attempts": 3}


def policy_to_json(cfg: PolicyConfig) -> dict[str, Any]:
    """Canonical JSON form of a policy (what is persisted as a policy revision).

    The time-window keys are written when they differ from the "off" defaults, so revisions stored before
    these keys existed keep their content hash.
    """
    window = {k: (int(v) if isinstance(v, float) and v.is_integer() else v)  # 72 and 72.0 are one revision
              for k in WINDOW_POLICY_KEYS if (v := getattr(cfg, k)) != _WINDOW_DEFAULTS[k]}
    return {**window,
        "revision": cfg.revision, "timezone": cfg.timezone, "allowed_days": sorted(cfg.allowed_days),
        "reserves_bp": dict(sorted(cfg.reserves_bp.items())), "daily_cap_bp": cfg.daily_cap_bp,
        "weekly_window_key": cfg.weekly_window_key, "scope_id": cfg.scope_id,
        "mapping_revision": cfg.mapping_revision, "idle_rule_verified": cfg.idle_rule_verified,
        **{k: getattr(cfg, k) for k in _POLICY_FLOATS},
    }


def policy_from_json(data: Any, where: str = "policy") -> PolicyConfig:
    d = _check_keys(data, where, _POLICY_REQUIRED, _POLICY_OPTIONAL)
    days = d["allowed_days"]
    if not isinstance(days, list) or not days:
        raise ConfigError(f"{where}.allowed_days must be a non-empty list")
    reserves = d["reserves_bp"]
    if not isinstance(reserves, dict) or not reserves:
        raise ConfigError(f"{where}.reserves_bp must be a non-empty object")
    kwargs: dict[str, Any] = {}
    for key in _POLICY_FLOATS:
        if key in d:
            kwargs[key] = _number(d[key], f"{where}.{key}")
    if "idle_rule_verified" in d:
        kwargs["idle_rule_verified"] = _bool(d["idle_rule_verified"], f"{where}.idle_rule_verified")
    for key in ("run_before_weekly_reset_hours", "short_tail_minutes"):
        if d.get(key) is not None:
            kwargs[key] = _number(d[key], f"{where}.{key}")
    if "short_reset_margin_s" in d:
        kwargs["short_reset_margin_s"] = _number(d["short_reset_margin_s"], f"{where}.short_reset_margin_s")
    if "kickstart" in d:
        kwargs["kickstart"] = _bool(d["kickstart"], f"{where}.kickstart")
    for key in ("kickstart_max_short_bp", "kickstart_max_attempts"):
        if key in d:
            if isinstance(d[key], bool) or not isinstance(d[key], int):
                raise ConfigError(f"{where}.{key} must be a positive integer")
            kwargs[key] = d[key]
    if "kickstart_retry_after_s" in d:
        kwargs["kickstart_retry_after_s"] = _number(d["kickstart_retry_after_s"], f"{where}.kickstart_retry_after_s")
    for key in ("daily_cap_bp", "weekly_window_key"):
        if d.get(key) is not None:
            kwargs[key] = d[key]
    try:
        return PolicyConfig(
            revision=_str(d["revision"], f"{where}.revision"), timezone=_str(d["timezone"], f"{where}.timezone"),
            allowed_days=frozenset(days), reserves_bp=dict(reserves), scope_id=_str(d["scope_id"], f"{where}.scope_id"),
            mapping_revision=_str(d["mapping_revision"], f"{where}.mapping_revision"), **kwargs)
    except (ValueError, TypeError) as exc:
        raise ConfigError(f"{where}: {exc}") from exc


def _env_number(raw: str, name: str, *, nullable: bool) -> float | None:
    text = raw.strip()
    if nullable and text.lower() in ("none", "null"):
        return None
    try:
        value = float(text)
    except ValueError:
        raise ConfigError(f"environment {name}={raw!r} is not a number" + (" or none/null" if nullable else "")) from None
    if not math.isfinite(value):
        raise ConfigError(f"environment {name}={raw!r} must be finite")
    return int(value) if value == int(value) else value


def _env_value(key: str, raw: str) -> Any:
    name = WINDOW_POLICY_ENV[key]
    if key in ("run_before_weekly_reset_hours", "short_tail_minutes"):
        value = _env_number(raw, name, nullable=True)
        if value is not None and value <= 0:
            raise ConfigError(f"environment {name}={raw!r} must be positive")
        if key == "short_tail_minutes" and value is not None and not 1 <= value <= 300:
            raise ConfigError(f"environment {name}={raw!r} must be within [1, 300]")
        return value
    if key in ("short_reset_margin_s", "kickstart_retry_after_s"):
        value = _env_number(raw, name, nullable=False)
        if value < 0:
            raise ConfigError(f"environment {name}={raw!r} must be >= 0")
        return value
    if key == "kickstart":
        text = raw.strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
        raise ConfigError(f"environment {name}={raw!r} must be true or false")
    value = _env_number(raw, name, nullable=False)
    if value != int(value) or value <= 0:
        raise ConfigError(f"environment {name}={raw!r} must be a positive integer")
    return int(value)


def apply_window_env(data: Any, env: Mapping[str, str]) -> tuple[Any, dict[str, str]]:
    """Layer the SCHED_* environment over the file's `policy` object.

    Returns (policy data, source per time-window key: "env" | "file" | "default"). The environment wins;
    an invalid value raises ConfigError (startup is refused). When an override changes a value, the revision
    label gains a suffix derived from the changed values, so the change is a new persisted policy revision.
    """
    if not isinstance(data, dict):
        return data, {}
    merged = dict(data)
    sources = {k: ("file" if k in data else "default") for k in WINDOW_POLICY_KEYS}
    changed: dict[str, Any] = {}
    for key in WINDOW_POLICY_KEYS:
        raw = env.get(WINDOW_POLICY_ENV[key])
        if raw is None:
            continue
        value = _env_value(key, raw)
        sources[key] = "env"
        if value != data.get(key, _WINDOW_DEFAULTS[key]):
            changed[key] = value
        merged[key] = value
    if changed and isinstance(merged.get("revision"), str) and merged["revision"]:
        digest = hashlib.sha256(json.dumps(changed, sort_keys=True).encode()).hexdigest()[:8]
        merged["revision"] = f"{merged['revision']}+env.{digest}"
    return merged, sources


def settlement_from_json(data: Any, where: str = "settlement") -> SettlementConfig:
    d = _check_keys(data, where, set(), {"deadline_s", "poll_interval_s", "zero_delta_is_settlement",
                                          "early_settle_stable_reads", "zero_delta_precision_bound_bp"})
    kwargs: dict[str, Any] = {}
    for key in ("deadline_s", "poll_interval_s"):
        if key in d:
            kwargs[key] = _number(d[key], f"{where}.{key}")
    if "zero_delta_is_settlement" in d:
        kwargs["zero_delta_is_settlement"] = _bool(d["zero_delta_is_settlement"], f"{where}.zero_delta_is_settlement")
    if "zero_delta_precision_bound_bp" in d:
        b = d["zero_delta_precision_bound_bp"]
        if b is not None and (isinstance(b, bool) or not isinstance(b, int)):
            raise ConfigError(f"{where}.zero_delta_precision_bound_bp must be a positive integer or null")
        kwargs["zero_delta_precision_bound_bp"] = b
    if d.get("early_settle_stable_reads") is not None:
        n = d["early_settle_stable_reads"]
        if isinstance(n, bool) or not isinstance(n, int):
            raise ConfigError(f"{where}.early_settle_stable_reads must be an integer or null")
        kwargs["early_settle_stable_reads"] = n
    try:
        return SettlementConfig(**kwargs)
    except ValueError as exc:
        raise ConfigError(f"{where}: {exc}") from exc


# ----------------------------------------------------------------------- config


@dataclass(frozen=True)
class InstanceConfig:
    path: str  # absolute path of the configuration file
    provider: str
    state_dir: str
    artifact_root: str
    workspace_roots: Mapping[str, str]
    repositories: Mapping[str, str]
    policy: PolicyConfig
    settlement: SettlementConfig
    workloads: tuple[str, ...]
    execution: ExecutionProfile
    codex_command: str | None = None
    contract_status: str | None = None
    identity_fingerprint: str | None = None
    estimate_catalog: str | None = None
    fake_scenario: str | None = None
    policy_sources: Mapping[str, str] = field(default_factory=dict)  # time-window key -> env | file | default

    @property
    def db_path(self) -> str:
        return os.path.join(self.state_dir, "scheduler.db")

    @property
    def wake_path(self) -> str:
        return os.path.join(self.state_dir, "wake")

    @property
    def simulation(self) -> bool:
        return self.provider == "fake"

    @property
    def execution_label(self) -> str:
        e = self.execution
        return f"{e.model}/{e.effort}/{e.service_tier}"

    def workspace_root(self, workload: str) -> str:
        if workload in self.workspace_roots:
            return self.workspace_roots[workload]
        if workload in SIM_WORKLOADS:
            return os.path.join(self.state_dir, "sim-workspace", workload)
        raise ConfigError(f"no workspace root configured for {workload!r}")


def _resolve(base: str, value: Any, where: str) -> str:
    raw = _str(value, where)
    return os.path.normpath(raw if os.path.isabs(raw) else os.path.join(base, raw))


def _nested(a: str, b: str) -> bool:
    a, b = os.path.realpath(a), os.path.realpath(b)
    return a == b or a.startswith(b + os.sep) or b.startswith(a + os.sep)


_TOP_REQUIRED = {"config_version", "provider", "paths", "policy", "workloads", "execution_profile"}
_TOP_OPTIONAL = {"settlement", "codex", "estimate_catalog", "fake_scenario"}


def load_config(path: str | os.PathLike, *, provider: str | None = None,
                environ: Mapping[str, str] | None = None) -> InstanceConfig:
    """Load and validate a configuration file. `provider` overrides the file's provider (simulation flag).

    `environ` (default: the process environment) supplies the SCHED_* time-window overrides."""
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise ConfigError(f"cannot read config {str(p)!r}: {exc.strerror}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"config is not valid JSON: {exc.msg}") from exc
    return parse_config(data, os.path.abspath(p), provider=provider, environ=environ)


def parse_config(data: Any, config_path: str, *, provider: str | None = None,
                 environ: Mapping[str, str] | None = None) -> InstanceConfig:
    base = os.path.dirname(config_path)
    d = _check_keys(data, "config", _TOP_REQUIRED, _TOP_OPTIONAL)
    if d["config_version"] != CONFIG_VERSION or isinstance(d["config_version"], bool):
        raise ConfigError(f"config_version must be {CONFIG_VERSION}")
    file_provider = d["provider"]
    if file_provider not in PROVIDERS:
        raise ConfigError(f"provider must be one of {list(PROVIDERS)}")
    effective = provider or file_provider

    paths = _check_keys(d["paths"], "paths", {"state_dir", "artifact_root"}, {"workspace_roots", "repositories"})
    state_dir = _resolve(base, paths["state_dir"], "paths.state_dir")
    artifact_root = _resolve(base, paths["artifact_root"], "paths.artifact_root")
    roots_raw = paths.get("workspace_roots", {})
    if not isinstance(roots_raw, dict):
        raise ConfigError("paths.workspace_roots must be an object")
    repos_raw = paths.get("repositories", {})
    if not isinstance(repos_raw, dict):
        raise ConfigError("paths.repositories must be an object")

    workloads = d["workloads"]
    if not isinstance(workloads, list) or not workloads or len(set(workloads)) != len(workloads):
        raise ConfigError("workloads must be a non-empty list of distinct profile names")
    for name in workloads:
        if name not in REAL_WORKLOADS + SIM_WORKLOADS:
            raise ConfigError(f"unknown workload profile {name!r}; known: {list(REAL_WORKLOADS + SIM_WORKLOADS)}")
        if name in SIM_WORKLOADS and effective != "fake":
            raise ConfigError(f"workload {name!r} is a simulation profile and requires the fake provider")
    unknown_roots = sorted(set(roots_raw) - set(REAL_WORKLOADS) - set(SIM_WORKLOADS))
    if unknown_roots:
        raise ConfigError(f"paths.workspace_roots: unknown workloads {unknown_roots}")
    roots = {k: _resolve(base, v, f"paths.workspace_roots.{k}") for k, v in roots_raw.items()}
    for name in workloads:
        if name in REAL_WORKLOADS and name not in roots:
            raise ConfigError(f"paths.workspace_roots.{name} is required because the workload is enabled")
    repos = {_str(k, "paths.repositories key"): _resolve(base, v, f"paths.repositories.{k}") for k, v in repos_raw.items()}
    if "deepalpha-dev" in workloads and not repos:
        raise ConfigError("paths.repositories needs at least one repository when deepalpha-dev is enabled")

    named = {"state_dir": state_dir, "artifact_root": artifact_root, **{f"workspace_roots.{k}": v for k, v in roots.items()}}
    items = list(named.items())
    for i, (na, pa) in enumerate(items):
        for nb, pb in items[i + 1:]:
            if _nested(pa, pb):
                raise ConfigError(f"paths.{na} and paths.{nb} must not be equal or nested")

    policy_data, policy_sources = apply_window_env(d["policy"], os.environ if environ is None else environ)
    policy = policy_from_json(policy_data)
    if not set(policy.reserves_bp) <= set(WINDOW_KEYS):
        raise ConfigError(f"policy.reserves_bp keys must be within {list(WINDOW_KEYS)}")
    if effective == "codex" and policy.mapping_revision != CODEX_MAPPING_REVISION:
        raise ConfigError(f"policy.mapping_revision must be {CODEX_MAPPING_REVISION!r} for the codex provider")
    settlement = settlement_from_json(d.get("settlement", {}))

    ex = _check_keys(d["execution_profile"], "execution_profile", {"model", "effort", "service_tier"})
    execution = ExecutionProfile(*(_str(ex[k], f"execution_profile.{k}") for k in ("model", "effort", "service_tier")))

    codex_command = contract = fingerprint = None
    if "codex" in d:
        c = _check_keys(d["codex"], "codex", set(), {"command", "contract_status", "identity_fingerprint"})
        codex_command = _str(c["command"], "codex.command") if "command" in c else None
        contract = _resolve(base, c["contract_status"], "codex.contract_status") if "contract_status" in c else None
        fingerprint = _str(c["identity_fingerprint"], "codex.identity_fingerprint") if "identity_fingerprint" in c else None
    if effective == "codex":
        missing = [k for k, v in (("command", codex_command), ("contract_status", contract),
                                  ("identity_fingerprint", fingerprint)) if v is None]
        if missing:
            raise ConfigError(f"codex.{', codex.'.join(missing)} required for the codex provider")
    catalog = _resolve(base, d["estimate_catalog"], "estimate_catalog") if d.get("estimate_catalog") else None
    scenario = _resolve(base, d["fake_scenario"], "fake_scenario") if d.get("fake_scenario") else None
    if scenario is not None and effective != "fake":
        raise ConfigError("fake_scenario requires the fake provider")
    return InstanceConfig(
        path=config_path, provider=effective, state_dir=state_dir, artifact_root=artifact_root,
        workspace_roots=roots, repositories=repos, policy=policy, settlement=settlement,
        workloads=tuple(workloads), execution=execution, codex_command=codex_command, contract_status=contract,
        identity_fingerprint=fingerprint, estimate_catalog=catalog, fake_scenario=scenario,
        policy_sources=policy_sources)
