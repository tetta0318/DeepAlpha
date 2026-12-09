"""P0.4 gate: live dispatch stays disabled unless the Phase 0 evidence is on record.

The status file (scheduler/contract/status.json) is the only place that can
flip a verification flag, and only after live evidence exists. A missing file is
the default (everything unverified). A malformed file raises ContractError;
callers must treat that as "disabled".
Public: DispatchGate, load_status, live_dispatch_allowed. Imports only the stdlib.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from ..interfaces import ExecutionProfile

DEFAULT_SCENARIOS = (
    "429_rate_limit_error",
    "missing_data",
    "identity_drift",
    "duplicate_events",
    "delayed_accounting",
    "ambiguous_dispatch",
)

# Reason codes
BINARY_UNVERIFIED = "binary_unverified"
BINARY_VERSION_MISMATCH = "binary_version_mismatch"
SCHEMA_UNVERIFIED = "schema_unverified"
SCHEMA_DIGEST_DRIFT = "schema_digest_drift"
MAPPING_UNVERIFIED = "mapping_unverified"
MAPPING_REVISION_MISMATCH = "mapping_revision_mismatch"
PROFILE_UNVERIFIED = "profile_unverified"
INCLUDED_ONLY_UNVERIFIED = "included_only_unverified"
SUPERVISED_TURN_UNVERIFIED = "supervised_turn_unverified"
IDENTITY_NOT_OK = "identity_not_ok"


class ContractError(ValueError):
    pass


@dataclass(frozen=True)
class ProfileStatus:
    profile: ExecutionProfile
    verified: bool = False


@dataclass(frozen=True)
class ContractStatus:
    binary_version: str | None = None  # pinned, e.g. "codex-cli 0.163.0"; None = unverified
    schema_sha256: str | None = None
    mapping_revision: str | None = None
    profiles: tuple[ProfileStatus, ...] = ()
    included_only_verified: bool = False
    supervised_turn_verified: bool = False
    fixture_only_scenarios: tuple[str, ...] = DEFAULT_SCENARIOS

    def to_json(self) -> dict[str, Any]:
        return {
            "binary_version": self.binary_version,
            "schema_sha256": self.schema_sha256,
            "mapping_revision": self.mapping_revision,
            "profiles": [
                {"model": p.profile.model, "effort": p.profile.effort,
                 "service_tier": p.profile.service_tier, "verified": p.verified}
                for p in self.profiles
            ],
            "included_only_verified": self.included_only_verified,
            "supervised_turn_verified": self.supervised_turn_verified,
            "fixture_only_scenarios": list(self.fixture_only_scenarios),
        }


def default_status() -> ContractStatus:
    return ContractStatus()


def _opt_str(data: Mapping[str, Any], key: str) -> str | None:
    value = data.get(key)
    if value is not None and not isinstance(value, str):
        raise ContractError(f"{key} must be a string or null")
    return value


def _flag(data: Mapping[str, Any], key: str) -> bool:
    value = data.get(key, False)
    if not isinstance(value, bool):
        raise ContractError(f"{key} must be a boolean")
    return value


def status_from_json(data: Any) -> ContractStatus:
    if not isinstance(data, dict):
        raise ContractError("status must be a JSON object")
    profiles = []
    for raw in data.get("profiles", []):
        if not isinstance(raw, dict) or not all(isinstance(raw.get(k), str) for k in ("model", "effort", "service_tier")):
            raise ContractError("each profile needs string model, effort and service_tier")
        profiles.append(ProfileStatus(ExecutionProfile(raw["model"], raw["effort"], raw["service_tier"]),
                                      _flag(raw, "verified")))
    scenarios = data.get("fixture_only_scenarios", list(DEFAULT_SCENARIOS))
    if not isinstance(scenarios, list) or not all(isinstance(s, str) for s in scenarios):
        raise ContractError("fixture_only_scenarios must be a list of strings")
    return ContractStatus(
        binary_version=_opt_str(data, "binary_version"),
        schema_sha256=_opt_str(data, "schema_sha256"),
        mapping_revision=_opt_str(data, "mapping_revision"),
        profiles=tuple(profiles),
        included_only_verified=_flag(data, "included_only_verified"),
        supervised_turn_verified=_flag(data, "supervised_turn_verified"),
        fixture_only_scenarios=tuple(scenarios),
    )


def load_status(path: str | Path) -> ContractStatus:
    p = Path(path)
    if not p.exists():
        return default_status()
    try:
        return status_from_json(json.loads(p.read_text(encoding="utf-8")))
    except json.JSONDecodeError as exc:
        raise ContractError(f"invalid JSON: {exc.msg}") from exc


@dataclass(frozen=True)
class DispatchGate:
    allowed: bool
    reasons: tuple[str, ...] = field(default=())


def live_dispatch_allowed(
    status: ContractStatus,
    observed_version: str | None,
    observed_schema_digest: str | None,
    profile: ExecutionProfile,
    identity_ok: bool,
    observed_mapping_revision: str | None = None,
) -> DispatchGate:
    """Allowed only when every check passes; otherwise all failing reason codes.

    Eligibility from a live `ordinaryUsageAllowed` reading is checked by the
    caller from `QuotaObservation.evidence`; this gate covers the recorded
    contract (a recorded `included_only_verified` is required here).
    """
    reasons: list[str] = []
    if status.binary_version is None:
        reasons.append(BINARY_UNVERIFIED)
    elif observed_version != status.binary_version:
        reasons.append(BINARY_VERSION_MISMATCH)
    if status.schema_sha256 is None:
        reasons.append(SCHEMA_UNVERIFIED)
    elif observed_schema_digest != status.schema_sha256:
        reasons.append(SCHEMA_DIGEST_DRIFT)
    if status.mapping_revision is None:
        reasons.append(MAPPING_UNVERIFIED)
    elif observed_mapping_revision is not None and observed_mapping_revision != status.mapping_revision:
        reasons.append(MAPPING_REVISION_MISMATCH)
    if not any(p.verified and p.profile == profile for p in status.profiles):
        reasons.append(PROFILE_UNVERIFIED)
    if not status.included_only_verified:
        reasons.append(INCLUDED_ONLY_UNVERIFIED)
    if not status.supervised_turn_verified:
        reasons.append(SUPERVISED_TURN_UNVERIFIED)
    if identity_ok is not True:
        reasons.append(IDENTITY_NOT_OK)
    return DispatchGate(not reasons, tuple(reasons))
