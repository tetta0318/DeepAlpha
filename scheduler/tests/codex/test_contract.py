import json
from pathlib import Path

import pytest

from allowance_scheduler.codex import contract as c

PROFILE = c.ExecutionProfile("m1", "medium", "standard")
OTHER = c.ExecutionProfile("m2", "high", "standard")
CONTRACT_DIR = Path(__file__).resolve().parents[2] / "contract"


def verified(**overrides):
    base = dict(
        binary_version="codex-cli 0.163.0",
        schema_sha256="abc",
        mapping_revision="r1",
        profiles=(c.ProfileStatus(PROFILE, True),),
        included_only_verified=True,
        supervised_turn_verified=True,
    )
    base.update(overrides)
    return c.ContractStatus(**base)


def gate(status, **kw):
    args = dict(observed_version="codex-cli 0.163.0", observed_schema_digest="abc", profile=PROFILE,
                identity_ok=True)
    args.update(kw)
    return c.live_dispatch_allowed(status, args["observed_version"], args["observed_schema_digest"],
                                   args["profile"], args["identity_ok"], args.get("observed_mapping_revision"))


def test_fully_verified_allows():
    g = gate(verified())
    assert g.allowed and g.reasons == ()


def test_default_status_disables_with_all_reasons():
    g = gate(c.default_status())
    assert not g.allowed
    assert {c.BINARY_UNVERIFIED, c.SCHEMA_UNVERIFIED, c.MAPPING_UNVERIFIED, c.PROFILE_UNVERIFIED,
            c.INCLUDED_ONLY_UNVERIFIED, c.SUPERVISED_TURN_UNVERIFIED} <= set(g.reasons)


def test_shipped_status_file_pins_the_verified_contract():
    status = c.load_status(CONTRACT_DIR / "status.json")
    assert status.binary_version == "codex-cli 0.163.0"
    assert status.included_only_verified and status.supervised_turn_verified
    verified_profile = c.ExecutionProfile("gpt-6.1-terra", "low", "default")
    ok = c.live_dispatch_allowed(status, status.binary_version, status.schema_sha256, verified_profile, True,
                                 observed_mapping_revision=status.mapping_revision)
    assert ok.allowed
    other = c.live_dispatch_allowed(status, status.binary_version, status.schema_sha256,
                                    c.ExecutionProfile("gpt-6.1-terra", "high", "default"), True,
                                    observed_mapping_revision=status.mapping_revision)
    assert not other.allowed and c.PROFILE_UNVERIFIED in other.reasons
    drift = c.live_dispatch_allowed(status, "codex-cli 0.164.0", status.schema_sha256, verified_profile, True,
                                    observed_mapping_revision=status.mapping_revision)
    assert not drift.allowed


@pytest.mark.parametrize("override,reason", [
    (dict(included_only_verified=False), c.INCLUDED_ONLY_UNVERIFIED),
    (dict(supervised_turn_verified=False), c.SUPERVISED_TURN_UNVERIFIED),
    (dict(profiles=(c.ProfileStatus(PROFILE, False),)), c.PROFILE_UNVERIFIED),
    (dict(profiles=(c.ProfileStatus(OTHER, True),)), c.PROFILE_UNVERIFIED),
    (dict(mapping_revision=None), c.MAPPING_UNVERIFIED),
    (dict(binary_version=None), c.BINARY_UNVERIFIED),
    (dict(schema_sha256=None), c.SCHEMA_UNVERIFIED),
])
def test_each_unverified_item_disables(override, reason):
    g = gate(verified(**override))
    assert not g.allowed and reason in g.reasons


def test_version_digest_mapping_drift_and_identity():
    assert c.BINARY_VERSION_MISMATCH in gate(verified(), observed_version="codex-cli 0.164.0").reasons
    assert c.BINARY_VERSION_MISMATCH in gate(verified(), observed_version=None).reasons
    assert c.SCHEMA_DIGEST_DRIFT in gate(verified(), observed_schema_digest="zzz").reasons
    assert c.SCHEMA_DIGEST_DRIFT in gate(verified(), observed_schema_digest=None).reasons
    assert c.MAPPING_REVISION_MISMATCH in gate(verified(), observed_mapping_revision="r2").reasons
    assert gate(verified(), observed_mapping_revision="r1").allowed
    assert c.IDENTITY_NOT_OK in gate(verified(), identity_ok=False).reasons


def test_load_roundtrip_missing_and_malformed(tmp_path):
    status = verified(fixture_only_scenarios=("x",))
    path = tmp_path / "s.json"
    path.write_text(json.dumps(status.to_json()))
    assert c.load_status(path) == status
    assert c.load_status(tmp_path / "missing.json") == c.default_status()
    path.write_text("{not json")
    with pytest.raises(c.ContractError):
        c.load_status(path)
    path.write_text(json.dumps({"included_only_verified": "yes"}))
    with pytest.raises(c.ContractError):
        c.load_status(path)
    path.write_text("[]")
    with pytest.raises(c.ContractError):
        c.load_status(path)
