"""The supervised live runner, exercised only against a synthetic in-process server."""

import json

import pytest
from fake_appserver import FakeAppServer, result_json
from phase2_env import THU_NOON
from test_phase3_workloads import SUBMISSION

from allowance_scheduler.codex_quota import compute_fingerprint
from allowance_scheduler.interfaces import FakeClock
from allowance_scheduler.live import main

FP = compute_fingerprint("Synthetic.User@example.com", "plus")
READ_ONLY_METHODS = {"initialize", "account/read", "account/rateLimits/read"}


@pytest.fixture
def setup(tmp_path):
    docs = tmp_path / "docs"
    docs.mkdir()
    (docs / "orientation.md").write_text("welcome")
    (docs / "first-week.md").write_text("week one")
    submission = tmp_path / "task.json"
    submission.write_text(json.dumps({**SUBMISSION, "slices": ["whole-section"]}))
    contract = tmp_path / "status.json"
    contract.write_text(json.dumps({
        "binary_version": "codex-cli 0.163.0", "schema_sha256": "d" * 64, "mapping_revision": "codex-0.163.0-r1",
        "profiles": [], "included_only_verified": False, "supervised_turn_verified": False}))
    common = ["--submission", str(submission), "--state-dir", str(tmp_path / "state"),
              "--workspace-root", str(docs), "--artifact-root", str(tmp_path / "artifacts"),
              "--model", "gpt-synthetic", "--effort", "medium", "--timezone", "Asia/Tokyo"]
    run = ["run", *common, "--contract", str(contract), "--identity-fingerprint", FP, "--codex-command", "codex"]
    return tmp_path, common, run


def server_factory(servers, respond=lambda p, q: result_json()):
    def factory(argv):
        assert argv[-3:] == ["app-server", "--listen", "stdio://"]
        srv = FakeAppServer(respond, client=False)
        servers.append(srv)
        return srv.transport
    return factory


def test_plan_prints_the_spend_and_validates_the_submission(setup, capsys):
    tmp, common, _ = setup
    assert main(["plan", *common]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["workload"] == "document-synthesis v1" and out["max_started_turns"] == 1
    assert out["sandbox"] == "read-only" and "no credits" in out["spend"]
    (tmp / "task.json").write_text(json.dumps({**SUBMISSION, "payload": {"goal": "x"}}))
    assert main(["plan", *common]) == 2


def test_run_never_starts_codex_without_confirmation(setup):
    _, _, run = setup

    def factory(argv):
        raise AssertionError("codex must not be started")

    assert main(run, transport_factory=factory) == 2
    assert main([*run, "--supervised-run"], transport_factory=factory) == 2


def test_run_refuses_when_the_recorded_contract_is_unverified(setup):
    _, _, run = setup
    servers = []
    code = main([*run, "--confirm-live"], transport_factory=server_factory(servers),
                version_fn=lambda c: "codex-cli 0.163.0", digest_fn=lambda c: "d" * 64)
    assert code == 3
    assert set(servers[0].methods) <= READ_ONLY_METHODS and servers[0].turn_params == []
    servers[0].close()


def test_supervised_run_waives_only_the_three_supervised_reasons(setup):
    _, _, run = setup
    servers = []
    code = main([*run, "--confirm-live", "--supervised-run"], transport_factory=server_factory(servers),
                version_fn=lambda c: "codex-cli 0.164.0", digest_fn=lambda c: "d" * 64)
    assert code == 3 and servers[0].turn_params == []  # binary drift is never waived
    servers[0].close()


def test_supervised_run_dispatches_at_most_the_turn_cap(setup):
    tmp, _, run = setup
    servers = []
    clock = FakeClock(THU_NOON)
    code = main([*run, "--confirm-live", "--supervised-run", "--out", str(tmp / "summary.json")],
                transport_factory=server_factory(servers), clock=clock,
                version_fn=lambda c: "codex-cli 0.163.0", digest_fn=lambda c: "d" * 64)
    srv = servers[0]
    assert len(srv.turn_params) == 1  # one turn, never replayed
    assert set(srv.methods) <= {"initialize", "account/read", "account/rateLimits/read", "thread/start",
                                "thread/resume", "thread/turns/list", "turn/start", "turn/interrupt"}
    summary = json.loads((tmp / "summary.json").read_text())
    assert summary["attempts"] and summary["task_state"] in ("succeeded", "active", "failed")
    assert code in (0, 1)
    srv.close()
