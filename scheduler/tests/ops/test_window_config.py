"""P1.9: time-window settings in the instance config, SCHED_* overrides, status display, internal workload."""

import json

import pytest
from support.cli_env import Cli, config_json, policy_json, task_json, write_instance

from allowance_scheduler.ops.config import (
    WINDOW_POLICY_ENV,
    ConfigError,
    parse_config,
    policy_from_json,
    policy_to_json,
)
from allowance_scheduler.ops.reasons import category

FILE_WINDOW = {"run_before_weekly_reset_hours": 72, "short_tail_minutes": 60, "kickstart": True,
               "kickstart_max_short_bp": 250, "short_reset_margin_s": 30,
               "kickstart_retry_after_s": 600, "kickstart_max_attempts": 5}


def load(tmp_path, policy=None, env=None):
    cfg = config_json(policy=policy_json(**(policy or {})))
    return parse_config(cfg, str(tmp_path / "c.json"), environ=env or {})


# ------------------------------------------------------------------ the file


def test_file_settings_are_parsed_and_round_trip():
    pol = policy_from_json(policy_json(**FILE_WINDOW))
    assert (pol.run_before_weekly_reset_hours, pol.short_tail_minutes, pol.kickstart, pol.kickstart_max_short_bp,
            pol.short_reset_margin_s) == (72, 60, True, 250, 30)
    assert policy_from_json(policy_to_json(pol)) == pol
    assert policy_to_json(pol)["run_before_weekly_reset_hours"] == 72


def test_defaults_leave_the_persisted_content_of_older_revisions_unchanged():
    plain = policy_to_json(policy_from_json(policy_json()))
    assert not set(plain) & set(WINDOW_POLICY_ENV)  # nothing is added when every key is at its "off" default
    assert policy_to_json(policy_from_json(policy_json(run_before_weekly_reset_hours=72.0))) == \
        policy_to_json(policy_from_json(policy_json(run_before_weekly_reset_hours=72)))


def test_null_means_no_limit_in_the_file():
    pol = policy_from_json(policy_json(run_before_weekly_reset_hours=None, short_tail_minutes=None))
    assert pol.run_before_weekly_reset_hours is None and pol.short_tail_minutes is None


@pytest.mark.parametrize("bad", [
    {"run_before_weekly_reset_hours": 0}, {"run_before_weekly_reset_hours": "72"},
    {"short_tail_minutes": 0}, {"short_tail_minutes": 301}, {"short_reset_margin_s": -1},
    {"kickstart": "true"}, {"kickstart_max_short_bp": 0}, {"kickstart_max_short_bp": 2.5},
    {"kickstart_max_short_bp": True}, {"unknown_window_key": 1},
])
def test_invalid_file_settings_are_config_errors(bad):
    with pytest.raises(ConfigError):
        policy_from_json(policy_json(**bad))


# ---------------------------------------------------------------- environment


ENV_CASES = [
    ("SCHED_RUN_BEFORE_WEEKLY_RESET_HOURS", "48", "run_before_weekly_reset_hours", 48),
    ("SCHED_RUN_BEFORE_WEEKLY_RESET_HOURS", "none", "run_before_weekly_reset_hours", None),
    ("SCHED_RUN_BEFORE_WEEKLY_RESET_HOURS", "NULL", "run_before_weekly_reset_hours", None),
    ("SCHED_SHORT_TAIL_MINUTES", "90.5", "short_tail_minutes", 90.5),
    ("SCHED_SHORT_TAIL_MINUTES", "null", "short_tail_minutes", None),
    ("SCHED_KICKSTART", "false", "kickstart", False),
    ("SCHED_KICKSTART", "True", "kickstart", True),
    ("SCHED_KICKSTART_MAX_SHORT_BP", "120", "kickstart_max_short_bp", 120),
    ("SCHED_SHORT_RESET_MARGIN_S", "0", "short_reset_margin_s", 0),
    ("SCHED_SHORT_RESET_MARGIN_S", "12.5", "short_reset_margin_s", 12.5),
    ("SCHED_KICKSTART_RETRY_AFTER_S", "0", "kickstart_retry_after_s", 0),
    ("SCHED_KICKSTART_RETRY_AFTER_S", "120.5", "kickstart_retry_after_s", 120.5),
    ("SCHED_KICKSTART_MAX_ATTEMPTS", "7", "kickstart_max_attempts", 7),
]


@pytest.mark.parametrize("name,raw,key,expected", ENV_CASES)
def test_environment_overrides_the_file(tmp_path, name, raw, key, expected):
    cfg = load(tmp_path, FILE_WINDOW, {name: raw})
    assert getattr(cfg.policy, key) == expected
    assert cfg.policy_sources[key] == "env"
    assert {k: v for k, v in cfg.policy_sources.items() if k != key} == {k: "file" for k in FILE_WINDOW if k != key}


def test_sources_distinguish_env_file_and_default(tmp_path):
    cfg = load(tmp_path, {"kickstart": True, "short_tail_minutes": 45}, {"SCHED_SHORT_TAIL_MINUTES": "30"})
    assert cfg.policy_sources == {"run_before_weekly_reset_hours": "default", "short_tail_minutes": "env",
                                  "kickstart": "file", "kickstart_max_short_bp": "default",
                                  "short_reset_margin_s": "default", "kickstart_retry_after_s": "default",
                                  "kickstart_max_attempts": "default"}
    assert cfg.policy.short_tail_minutes == 30 and cfg.policy.kickstart is True


@pytest.mark.parametrize("name,raw", [
    ("SCHED_RUN_BEFORE_WEEKLY_RESET_HOURS", "0"), ("SCHED_RUN_BEFORE_WEEKLY_RESET_HOURS", "-3"),
    ("SCHED_RUN_BEFORE_WEEKLY_RESET_HOURS", "soon"), ("SCHED_RUN_BEFORE_WEEKLY_RESET_HOURS", ""),
    ("SCHED_RUN_BEFORE_WEEKLY_RESET_HOURS", "nan"), ("SCHED_SHORT_TAIL_MINUTES", "0.9"),
    ("SCHED_SHORT_TAIL_MINUTES", "301"), ("SCHED_SHORT_TAIL_MINUTES", "inf"),
    ("SCHED_KICKSTART", "maybe"), ("SCHED_KICKSTART", ""), ("SCHED_KICKSTART_MAX_SHORT_BP", "0"),
    ("SCHED_KICKSTART_MAX_SHORT_BP", "1.5"), ("SCHED_KICKSTART_MAX_SHORT_BP", "none"),
    ("SCHED_SHORT_RESET_MARGIN_S", "-1"), ("SCHED_SHORT_RESET_MARGIN_S", "none"),
    ("SCHED_KICKSTART_RETRY_AFTER_S", "-1"), ("SCHED_KICKSTART_RETRY_AFTER_S", "none"),
    ("SCHED_KICKSTART_MAX_ATTEMPTS", "0"), ("SCHED_KICKSTART_MAX_ATTEMPTS", "2.5"),
])
def test_invalid_environment_values_refuse(tmp_path, name, raw):
    with pytest.raises(ConfigError) as exc:
        load(tmp_path, FILE_WINDOW, {name: raw})
    assert name in str(exc.value)


def test_invalid_environment_refuses_startup_with_exit_code_2(tmp_path):
    cfg = write_instance(tmp_path, scenario={})
    cli = Cli(cfg)
    for command in (("status",), ("run", "--dry-run"), ("run", "--once")):
        code, out = cli.json(*command, environ={"SCHED_KICKSTART": "maybe"})
        assert code == 2 and out["ok"] is False and out["error"]["code"] == "invalid_config"
        assert "SCHED_KICKSTART" in out["error"]["message"]
    assert not (tmp_path / "state" / "scheduler.db").exists()  # nothing started


def test_an_environment_change_is_a_new_policy_revision_without_migration(tmp_path):
    cli = Cli(write_instance(tmp_path, scenario={}, policy=FILE_WINDOW))
    code, first = cli.json("run", "--once", environ={})
    assert code == 0
    assert cli.json("status", environ={})[1]["policy"]["active_revision"] == "p1"
    code, second = cli.json("run", "--once", environ={"SCHED_SHORT_TAIL_MINUTES": "30"})
    assert code == 0  # a plain apply: these keys are not guarded
    active = cli.json("status", environ={"SCHED_SHORT_TAIL_MINUTES": "30"})[1]["policy"]
    assert active["active_revision"].startswith("p1+env.")
    ws = active["window_settings"]
    assert ws["short_tail_minutes"] == {"value": 30, "env": "SCHED_SHORT_TAIL_MINUTES", "source": "env"}
    code, third = cli.json("run", "--once", environ={})  # back to the file: the original revision again
    assert code == 0 and cli.json("status", environ={})[1]["policy"]["active_revision"] == "p1"


def test_same_value_from_the_environment_keeps_the_revision(tmp_path):
    cli = Cli(write_instance(tmp_path, scenario={}, policy=FILE_WINDOW))
    cli.json("run", "--once", environ={})
    cli.json("run", "--once", environ={"SCHED_SHORT_TAIL_MINUTES": "60"})
    st = cli.json("status", environ={"SCHED_SHORT_TAIL_MINUTES": "60"})[1]["policy"]
    assert st["active_revision"] == "p1" and st["window_settings"]["short_tail_minutes"]["source"] == "env"


# --------------------------------------------------------------------- status


def test_status_shows_applied_values_and_sources_in_json_and_human_output(tmp_path):
    cli = Cli(write_instance(tmp_path, scenario={}, policy={"kickstart": True, "short_tail_minutes": 45}))
    env = {"SCHED_RUN_BEFORE_WEEKLY_RESET_HOURS": "72"}
    cli.json("run", "--once", environ=env)
    code, st = cli.json("status", environ=env)
    ws = st["policy"]["window_settings"]
    assert ws["run_before_weekly_reset_hours"]["value"] == 72 and ws["run_before_weekly_reset_hours"]["source"] == "env"
    assert ws["short_tail_minutes"]["value"] == 45 and ws["short_tail_minutes"]["source"] == "file"
    assert ws["kickstart"]["source"] == "file" and ws["kickstart"]["value"] is True
    assert ws["kickstart_max_short_bp"] == {"value": 300, "env": "SCHED_KICKSTART_MAX_SHORT_BP", "source": "default"}
    assert ws["short_reset_margin_s"]["source"] == "default"
    assert ws["kickstart_retry_after_s"] == {"value": 900, "env": "SCHED_KICKSTART_RETRY_AFTER_S", "source": "default"}
    assert ws["kickstart_max_attempts"]["value"] == 3
    code, out, _ = cli.raw("status", environ=env)
    assert "run_before_weekly_reset_hours" in out and "source: env" in out and "source: file" in out
    assert "source: default" in out


def test_status_before_initialization_still_works_with_the_new_settings(tmp_path):
    cli = Cli(write_instance(tmp_path, scenario={}, policy=FILE_WINDOW))
    code, st = cli.json("status", environ={})
    assert code == 0 and st["initialized"] is False


def test_new_reason_codes_have_categories_and_status_explains_them(tmp_path):
    for code in ("outside_run_period", "before_short_tail", "kickstart"):
        assert category(code) == code
    scenario = {"windows": {"short": {"resets_in_s": 20000}, "weekly": {"resets_in_s": 400000}}, "speed": 1000000}
    cli = Cli(write_instance(tmp_path, scenario=scenario, policy={"run_before_weekly_reset_hours": 72}))
    cli.json("enqueue", str(task_json(tmp_path, "a")))
    code, step = cli.json("run", "--once", environ={})
    assert step["last_step"]["reasons"] == ["outside_run_period"]
    st = cli.json("status", environ={})[1]
    assert st["decision"]["reasons"] == ["outside_run_period"] and st["decision"]["categories"] == ["outside_run_period"]
    assert st["decision"]["next_check_at"]


# ------------------------------------------------------------- internal task


def test_window_kickstart_cannot_be_submitted_by_users(tmp_path):
    cli = Cli(write_instance(tmp_path, scenario={}))
    body = json.loads(task_json(tmp_path, "k").read_text())
    body.update(workload={"kind": "window-kickstart", "version": 1}, slices=["kickstart"], payload={})
    path = tmp_path / "k2.json"
    path.write_text(json.dumps(body))
    code, out = cli.json("enqueue", str(path))
    assert code == 2 and out["error"]["code"] == "submission_invalid"
    body["project_id"] = "_scheduler"
    path.write_text(json.dumps(body))
    assert cli.json("enqueue", str(path))[0] == 2
    assert cli.json("status")[1]["tasks"]["counts"] == {}


def test_window_kickstart_is_registered_for_the_simulation_and_codex_registries(tmp_path):
    from allowance_scheduler.interfaces import ExecutionProfile
    from allowance_scheduler.ops.wiring import build_instance_registry
    from allowance_scheduler.ops.wiring import build_registry

    cfg = parse_config(config_json(), str(tmp_path / "c.json"), environ={})
    registry, _ = build_instance_registry(cfg)
    impl = registry.get("window-kickstart", 1)
    assert impl is not None and impl.internal and impl.profile.sandbox == "read-only" and not impl.profile.network
    ex = ExecutionProfile("m", "e", "default")
    real = build_registry(document_root=str(tmp_path / "docs"), artifact_root=str(tmp_path / "art"),
                          worktree_root=str(tmp_path / "wt"), repositories={}, execution=ex)
    assert real.get("window-kickstart", 1) is not None
    ctx = impl.prepare_context("t1", "a1", {}, "kickstart", None)
    assert "OK" in ctx.prompt and ctx.settings["sandbox"] == "read-only" and ctx.settings["sim_workload"]
    from allowance_scheduler.interfaces import ResultStatus
    assert impl.validate_result("t1", "a1", {}, None, "anything at all").status is ResultStatus.COMPLETED
    assert "sim_workload" not in real.get("window-kickstart", 1).prepare_context("t1", "a1", {}, "kickstart", None).settings


def test_live_runner_reads_the_window_settings_from_the_instance_config(tmp_path, monkeypatch):
    """`scheduler live` takes the policy (file values and SCHED_* overrides) from the instance config."""
    from allowance_scheduler.ops.cli import main as scheduler

    (tmp_path / "docs").mkdir()
    sub = tmp_path / "s.json"
    sub.write_text(json.dumps({
        "schema_version": 1, "project_id": "p", "idempotency_key": "k", "workload": {"kind": "document-synthesis",
        "version": 1}, "slices": ["whole-section"],
        "payload": {"goal": "g", "sources": ["a.md"], "required_fields": ["summary"]}}))
    (tmp_path / "c.json").write_text(json.dumps(config_json(
        provider="codex", workloads=["document-synthesis"],
        paths={"state_dir": "st", "artifact_root": "a", "workspace_roots": {"document-synthesis": "docs"}},
        policy=policy_json(mapping_revision="codex-0.163.0-r1", **FILE_WINDOW),
        codex={"command": "codex", "contract_status": "x.json", "identity_fingerprint": "f" * 64})))
    argv = ["--config", str(tmp_path / "c.json"), "live", "plan", "--submission", str(sub)]
    for name in WINDOW_POLICY_ENV.values():
        monkeypatch.delenv(name, raising=False)
    assert scheduler(argv) == 0
    monkeypatch.setenv("SCHED_KICKSTART", "maybe")  # an invalid override refuses before anything starts
    assert scheduler(argv) == 2
