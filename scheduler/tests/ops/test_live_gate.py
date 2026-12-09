"""The CLI's live path goes through the same contract gate as live.py (synthetic App Server, no network)."""

import json

import pytest
from support.fake_appserver import result_json
from support.core_env import THU_NOON
from support.cli_env import Cli, snapshot, write_instance
from test_live import FP, READ_ONLY_METHODS, server_factory
from support.workload_fixtures import SUBMISSION

from allowance_scheduler.interfaces import FakeClock


@pytest.fixture
def live(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "orientation.md").write_text("welcome")
    (docs / "first-week.md").write_text("week one")
    cfg = write_instance(
        tmp_path, provider="codex", policy={"mapping_revision": "codex-0.163.0-r1"}, workloads=["document-synthesis"],
        paths={"state_dir": "state", "artifact_root": "art", "workspace_roots": {"document-synthesis": "docs"}},
        execution_profile={"model": "gpt-synthetic", "effort": "medium", "service_tier": "default"},
        codex={"command": "codex", "contract_status": "contract.json", "identity_fingerprint": FP})
    (tmp_path / "contract.json").write_text(json.dumps({
        "binary_version": "codex-cli 0.163.0", "schema_sha256": "d" * 64, "mapping_revision": "codex-0.163.0-r1",
        "profiles": [], "included_only_verified": False, "supervised_turn_verified": False}))
    task = tmp_path / "task.json"
    task.write_text(json.dumps({**SUBMISSION, "slices": ["whole-section"]}))
    cli = Cli(cfg)
    assert cli.json("enqueue", str(task))[0] == 0
    seams = dict(clock=FakeClock(THU_NOON), version_fn=lambda c: "codex-cli 0.163.0", digest_fn=lambda c: "d" * 64)
    return cli, tmp_path, seams


def test_run_without_the_gate_refuses_with_machine_stable_reason_codes_and_dispatches_nothing(live):
    cli, root, seams = live
    servers = []
    before = snapshot(root / "state" / "scheduler.db")
    code, events = cli.events("run", "--once", transport_factory=server_factory(servers), **seams)
    assert code == 3 and not events[-1]["ok"] and events[-1]["simulation"] is False
    refused = next(e for e in events if e["event"] == "refused")
    for reason in ("included_only_unverified", "supervised_turn_unverified", "profile_unverified"):
        assert reason in refused["reasons"]
    assert "unverified_setup" in refused["categories"]
    assert events[-1]["dispatched"] is False
    assert set(servers[0].methods) <= READ_ONLY_METHODS and servers[0].turn_params == []
    after = snapshot(root / "state" / "scheduler.db")
    assert {t: r for t, r in after.items() if t not in ("observation", "operator_event", "policy_revision",
                                                        "estimate_catalog", "scope")} == \
           {t: r for t, r in before.items() if t not in ("observation", "operator_event", "policy_revision",
                                                         "estimate_catalog", "scope")}
    assert [r for r in after["task"]] == [r for r in before["task"]]  # no task-state change either
    servers[0].close()


def test_loop_mode_also_refuses_at_startup_and_not_in_simulation_label(live):
    cli, root, seams = live
    servers = []
    code, out, err = cli.raw("run", transport_factory=server_factory(servers), **seams)
    assert code == 3 and "SIMULATION" not in out
    servers[0].close()


def test_live_dry_run_uses_only_read_only_methods_and_reports_the_gate(live):
    cli, root, seams = live
    servers = []
    before = snapshot(root / "state" / "scheduler.db")
    code, out = cli.json("run", "--dry-run", "--live-quota-read", transport_factory=server_factory(servers), **seams)
    assert code == 0 and out["quota_source"] == "live-readonly" and out["simulation"] is False
    assert set(servers[0].methods) <= READ_ONLY_METHODS and servers[0].turn_params == []
    assert out["gate"]["live_run_would_be_allowed"] is False
    assert "included_only_unverified" in out["gate"]["refusal_reasons"]
    assert snapshot(root / "state" / "scheduler.db") == before
    servers[0].close()


def test_run_refuses_when_the_contract_file_is_invalid(live):
    cli, root, seams = live
    (root / "contract.json").write_text("{not json")
    servers = []
    code, events = cli.events("run", "--once", transport_factory=server_factory(servers), **seams)
    assert code == 3
    refused = next(e for e in events if e["event"] == "refused")
    assert refused["reasons"] == ["contract_status_invalid"]
    servers[0].close()
