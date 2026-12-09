"""Instance configuration: strict validation and path resolution."""

import json
import os

import pytest
from support.cli_env import config_json, policy_json

from allowance_scheduler.ops.config import ConfigError, load_config, parse_config, policy_from_json, policy_to_json


def write(tmp_path, data, name="c.json"):
    p = tmp_path / name
    p.write_text(json.dumps(data))
    return p


def test_relative_paths_resolve_against_the_config_directory_not_the_cwd(tmp_path, monkeypatch):
    cfgdir = tmp_path / "etc"
    cfgdir.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    p = write(cfgdir, config_json(paths={"state_dir": "../var/state", "artifact_root": "art"}))
    cfg = load_config(p)
    assert cfg.state_dir == str(tmp_path / "var" / "state") and cfg.artifact_root == str(cfgdir / "art")
    assert cfg.db_path == str(tmp_path / "var" / "state" / "scheduler.db")
    assert not os.path.exists(cfg.state_dir)  # loading never creates anything
    abs_cfg = load_config(write(cfgdir, config_json(paths={"state_dir": str(tmp_path / "s"), "artifact_root": str(tmp_path / "a")}), "d.json"))
    assert abs_cfg.state_dir == str(tmp_path / "s")


def test_unknown_missing_and_mistyped_keys_are_errors(tmp_path):
    base = config_json()
    cases = [
        {**base, "surprise": 1},
        {k: v for k, v in base.items() if k != "policy"},
        {**base, "config_version": 2},
        {**base, "provider": "openai"},
        {**base, "workloads": []},
        {**base, "workloads": ["sim-notes", "sim-notes"]},
        {**base, "workloads": ["mystery"]},
        {**base, "paths": {"state_dir": "s"}},
        {**base, "paths": {"state_dir": "s", "artifact_root": "a", "extra": 1}},
        {**base, "paths": {"state_dir": 3, "artifact_root": "a"}},
        {**base, "paths": {"state_dir": "", "artifact_root": "a"}},
        {**base, "execution_profile": {"model": "m"}},
        {**base, "settlement": {"deadline_s": "soon"}},
        {**base, "settlement": {"bogus": 1}},
        {**base, "policy": policy_json(timezone="Mars/Olympus")},
        {**base, "policy": policy_json(allowed_days=[])},
        {**base, "policy": policy_json(reserves_bp={"short": 20000})},
        {**base, "policy": policy_json(reserves_bp={"hourly": 100})},
        {**base, "policy": {**policy_json(), "snapshot_max_age_s": -1}},
        {**base, "policy": {**policy_json(), "unknown": 1}},
        {**base, "fake_scenario": "x.json", "provider": "fake", "workloads": ["sim-notes"], "paths": {"state_dir": "s", "artifact_root": "a"}, "policy": policy_json(daily_cap_bp=500, weekly_window_key=None)},
    ]
    for i, case in enumerate(cases):
        with pytest.raises(ConfigError):
            parse_config(case, str(tmp_path / "c.json"))
    with pytest.raises(ConfigError):
        load_config(tmp_path / "missing.json")
    (tmp_path / "bad.json").write_text("{nope")
    with pytest.raises(ConfigError, match="not valid JSON"):
        load_config(tmp_path / "bad.json")


def test_paths_must_not_overlap_so_the_database_is_outside_task_writable_roots(tmp_path):
    for paths in ({"state_dir": "s", "artifact_root": "s/art"},
                  {"state_dir": "s", "artifact_root": "a", "workspace_roots": {"sim-notes": "s/ws"}},
                  {"state_dir": "s", "artifact_root": "a", "workspace_roots": {"sim-notes": "a"}}):
        with pytest.raises(ConfigError, match="nested"):
            parse_config(config_json(paths=paths), str(tmp_path / "c.json"))


def test_provider_rules_codex_requires_the_pinned_setup_and_sim_profiles_need_the_fake_provider(tmp_path):
    codex = config_json(provider="codex", workloads=["sim-notes"])
    with pytest.raises(ConfigError, match="simulation profile"):
        parse_config(codex, str(tmp_path / "c.json"))
    real = config_json(provider="codex", workloads=["document-synthesis"], policy=policy_json(mapping_revision="codex-0.163.0-r1"),
                       paths={"state_dir": "s", "artifact_root": "a", "workspace_roots": {"document-synthesis": "docs"}})
    with pytest.raises(ConfigError, match="codex"):
        parse_config(real, str(tmp_path / "c.json"))
    real["codex"] = {"command": "codex", "contract_status": "contract/status.json", "identity_fingerprint": "f" * 64}
    cfg = parse_config(real, str(tmp_path / "c.json"))
    assert cfg.provider == "codex" and cfg.contract_status == str(tmp_path / "contract" / "status.json")
    bad_map = {**real, "policy": policy_json(mapping_revision="other")}
    with pytest.raises(ConfigError, match="mapping_revision"):
        parse_config(bad_map, str(tmp_path / "c.json"))
    no_root = {**real, "paths": {"state_dir": "s", "artifact_root": "a"}}
    with pytest.raises(ConfigError, match="workspace_roots.document-synthesis"):
        parse_config(no_root, str(tmp_path / "c.json"))
    # the simulation flag may switch a codex configuration to the fake provider, but never the reverse
    sim = {**config_json(provider="codex", workloads=["sim-notes"], policy=policy_json(mapping_revision="codex-0.163.0-r1")),
           "codex": real["codex"]}
    assert parse_config(sim, str(tmp_path / "c.json"), provider="fake").simulation is True


def test_dev_workload_needs_repositories(tmp_path):
    data = config_json(provider="codex", workloads=["deepalpha-dev"], policy=policy_json(mapping_revision="codex-0.163.0-r1"),
                       paths={"state_dir": "s", "artifact_root": "a", "workspace_roots": {"deepalpha-dev": "wt"}},
                       codex={"command": "codex", "contract_status": "c.json", "identity_fingerprint": "f" * 64})
    with pytest.raises(ConfigError, match="repositories"):
        parse_config(data, str(tmp_path / "c.json"))
    data["paths"]["repositories"] = {"deepalpha": "repo"}
    assert parse_config(data, str(tmp_path / "c.json")).repositories == {"deepalpha": str(tmp_path / "repo")}


def test_policy_round_trips_through_its_canonical_json(tmp_path):
    cfg = parse_config(config_json(policy=policy_json(daily_cap_bp=1500, allowed_days=["thu", "fri", 6])), str(tmp_path / "c.json"))
    again = policy_from_json(policy_to_json(cfg.policy))
    assert again == cfg.policy and policy_to_json(again) == policy_to_json(cfg.policy)
    assert policy_to_json(cfg.policy)["allowed_days"] == [3, 4, 6]


def test_settlement_precision_bound_key(tmp_path):
    base = config_json()
    cfg = parse_config({**base, "settlement": {"zero_delta_precision_bound_bp": None}}, str(tmp_path / "c.json"))
    assert cfg.settlement.zero_delta_precision_bound_bp is None
    cfg = parse_config({**base, "settlement": {"zero_delta_precision_bound_bp": 50}}, str(tmp_path / "c.json"))
    assert cfg.settlement.zero_delta_precision_bound_bp == 50
    assert parse_config(base, str(tmp_path / "c.json")).settlement.zero_delta_precision_bound_bp == 100
    for bad in (0, -1, "x", True):
        with pytest.raises(ConfigError):
            parse_config({**base, "settlement": {"zero_delta_precision_bound_bp": bad}}, str(tmp_path / "c.json"))
