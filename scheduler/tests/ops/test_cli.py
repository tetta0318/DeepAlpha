"""CLI behaviour for every command (simulation provider, offline)."""

import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from support.cli_env import Cli, snapshot, task_json, write_instance

from allowance_scheduler.sim import provider as simulation
from allowance_scheduler.ops.cli import main
from allowance_scheduler.core.store import Store
from allowance_scheduler.ops.wake import Waiter, wake

SRC = str(Path(__file__).resolve().parents[2] / "src")


def make(tmp_path, scenario=None, **kw):
    cfg = write_instance(tmp_path, scenario=scenario, **kw)
    return Cli(cfg), tmp_path


def db_of(root: Path) -> Path:
    return root / "state" / "scheduler.db"


def edit_config(path: Path, fn):
    data = json.loads(path.read_text())
    fn(data)
    path.write_text(json.dumps(data))


def only_task(cli: Cli, *, all_tasks=True):
    code, st = cli.json("status", *(["--all"] if all_tasks else []))
    return st["tasks"]["list"]


# ------------------------------------------------------------------ basics


def test_missing_config_flag_and_invalid_config_are_usage_errors(tmp_path, capsys):
    assert main(["status"]) == 2
    bad = tmp_path / "c.json"
    bad.write_text("{}")
    code = main(["--config", str(bad), "--json", "status"])
    assert code == 2
    out = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert out["ok"] is False and out["error"]["code"] == "invalid_config"


def test_global_flags_work_before_and_after_the_command(tmp_path):
    cli, root = make(tmp_path)
    a = cli.json("status")[1]
    code, out, _ = Cli(cli.config).raw("status", "--json")
    assert code == 0 and json.loads(out)["command"] == "status"
    assert a["command"] == "status" and a["simulation"] is True


def test_human_output_is_labelled_as_simulation(tmp_path):
    cli, root = make(tmp_path)
    code, out, err = cli.raw("status")
    assert code == 0 and out.startswith("*** SIMULATION")
    code, out, err = cli.raw("run", "--dry-run")
    assert "SIMULATION" in out


# ----------------------------------------------------------------- enqueue


def test_enqueue_is_idempotent_validates_and_wakes(tmp_path):
    cli, root = make(tmp_path)
    wake_path = root / "state" / "wake"
    t = task_json(root, "a")
    code, first = cli.json("enqueue", str(t))
    assert code == 0 and first["duplicate"] is False and first["state"] == "queued"
    sig = os.stat(wake_path).st_mtime_ns
    time.sleep(0.01)
    code, again = cli.json("enqueue", str(t))
    assert code == 0 and again["duplicate"] is True and again["task_id"] == first["task_id"]
    assert os.stat(wake_path).st_mtime_ns != sig  # every enqueue wakes the worker
    assert len(only_task(cli)) == 1
    # same project and key with a different request: conflict
    changed = task_json(root, "a2", key="a", topic="other")
    code, err = cli.json("enqueue", str(changed))
    assert code == 4 and err["error"]["code"] == "idempotency_conflict"


@pytest.mark.parametrize("mutate,code", [
    (lambda s: s.update(slices=["no-such-slice"]), "submission_invalid"),
    (lambda s: s.update(payload={"topic": ""}), "submission_invalid"),
    (lambda s: s.update(workload={"kind": "document-synthesis", "version": 1}), "submission_invalid"),
    (lambda s: s.update(extra=1), "submission_invalid"),
])
def test_enqueue_rejects_invalid_submissions(tmp_path, mutate, code):
    cli, root = make(tmp_path)
    body = json.loads(task_json(root, "a").read_text())
    mutate(body)
    p = root / "bad.json"
    p.write_text(json.dumps(body))
    rc, out = cli.json("enqueue", str(p))
    assert rc == 2 and out["error"]["code"] == code


def test_enqueue_missing_and_malformed_files(tmp_path):
    cli, root = make(tmp_path)
    assert cli.json("enqueue", str(root / "nope.json"))[0] == 2
    (root / "x.json").write_text("{")
    assert cli.json("enqueue", str(root / "x.json"))[1]["error"]["code"] == "task_invalid_json"


# ------------------------------------------------------------------ status


def test_status_before_initialization_and_json_shape(tmp_path):
    cli, root = make(tmp_path)
    code, st = cli.json("status")
    assert code == 0 and st["initialized"] is False and st["reasons"] == ["empty_queue"]
    assert not db_of(root).exists()  # status never creates state
    cli.json("enqueue", str(task_json(root, "a")))
    code, st = cli.json("status")
    assert set(st) == {"schema", "command", "ok", "simulation", "simulation_label", "config", "provider", "now",
                       "state_dir", "database", "initialized", "scope_id", "policy", "control", "tasks", "decision",
                       "current_evaluation", "next_check_at", "observation", "ledger", "outstanding_settlement",
                       "reasons", "categories", "catalog_revision"}
    assert st["policy"]["active_revision"] == "p1" and st["policy"]["config_policy_pending"] is False
    assert st["tasks"]["counts"] == {"queued": 1}
    task = st["tasks"]["list"][0]
    assert task["state"] == "queued" and task["reason"] == "enqueued"
    assert st["ledger"]["charged_bp"] == 0 and st["ledger"]["day"] == "2026-12-10"


def test_status_reports_ledger_cap_reserves_source_age_and_policy_revision(tmp_path):
    cli, root = make(tmp_path, policy={"daily_cap_bp": 2000}, scenario={"usage_percent": 2})
    cli.json("enqueue", str(task_json(root, "a")))
    cli.json("run", "--once")
    code, st = cli.json("status", "--all")
    assert st["ledger"]["charged_bp"] == 200 and st["ledger"]["daily_cap_bp"] == 2000
    assert st["ledger"]["cap_remaining_bp"] == 1800
    assert st["policy"]["reserves_bp"] == {"short": 1000, "weekly": 1000}
    obs = st["observation"]
    assert obs["kind"] == "observation" and obs["source_age_s"] >= 0 and set(obs["windows"]) == {"short", "weekly"}
    assert st["decision"]["policy_revision"] == "p1"
    assert st["tasks"]["list"][0]["attempts"][0]["charged_bp"] == 200


# ---------------------------------------------------------------- dry run


def test_dry_run_never_mutates_the_database_or_simulation_state(tmp_path):
    cli, root = make(tmp_path)
    cli.json("enqueue", str(task_json(root, "a")))
    cli.json("enqueue", str(task_json(root, "b", key="b")))
    cli.json("run", "--once")
    before, sim_before = snapshot(db_of(root)), (root / "state" / "sim_state.json").read_text()
    wake_before = os.stat(root / "state" / "wake").st_mtime_ns
    for _ in range(3):
        code, out = cli.json("run", "--dry-run")
        assert code == 0 and out["dry_run"] is True and out["quota_source"] == "fixture:simulation"
    assert out["would_dispatch"]["slice"] == "small" and out["decision"]["action"] == "dispatch"
    assert snapshot(db_of(root)) == before
    assert (root / "state" / "sim_state.json").read_text() == sim_before
    assert os.stat(root / "state" / "wake").st_mtime_ns == wake_before
    tasks = {t["state"] for t in only_task(cli)}
    assert tasks == {"succeeded", "queued"}  # nothing was claimed or reserved


def test_dry_run_on_a_missing_instance_creates_nothing(tmp_path):
    cli, root = make(tmp_path)
    code, out = cli.json("run", "--dry-run")
    assert code == 0 and "empty_queue" in out["reasons"]
    assert not (root / "state").exists()


def test_dry_run_with_a_blocking_reason_reports_it_without_reading_when_not_needed(tmp_path):
    cli, root = make(tmp_path, policy={"allowed_days": [0]})  # Monday only; the simulation starts on a Thursday
    cli.json("enqueue", str(task_json(root, "a")))
    before = snapshot(db_of(root))
    code, out = cli.json("run", "--dry-run")
    assert out["reasons"] == ["disallowed_day"] and out["categories"] == ["disallowed_day"]
    assert snapshot(db_of(root)) == before


def test_dry_run_requires_an_explicit_quota_source(tmp_path):
    root = tmp_path
    docs, art = root / "docs", root / "art"
    docs.mkdir()
    (docs / "orientation.md").write_text("x")
    cfg = write_instance(root, provider="codex", policy={"mapping_revision": "codex-0.163.0-r1"},
                         paths={"state_dir": "state", "artifact_root": "art", "workspace_roots": {"document-synthesis": "docs"}},
                         workloads=["document-synthesis"],
                         codex={"command": "codex", "contract_status": "contract.json", "identity_fingerprint": "f" * 64})
    cli = Cli(cfg)
    from support.workload_fixtures import SUBMISSION
    p = root / "doc.json"
    p.write_text(json.dumps({**SUBMISSION, "slices": ["whole-section"]}))
    assert cli.json("enqueue", str(p))[0] == 0
    before = snapshot(db_of(root))
    code, out = cli.json("run", "--dry-run")
    assert code == 0 and out["quota_source"] == "none" and "no quota source selected" in out["note"]
    assert out["decision"]["action"] == "read_quota"
    assert snapshot(db_of(root)) == before


# --------------------------------------------------------------- run modes


def test_run_once_dispatches_at_most_one_attempt(tmp_path):
    cli, root = make(tmp_path)
    for k in "abc":
        cli.json("enqueue", str(task_json(root, k)))
    code, events = cli.events("run", "--once")
    assert code == 0 and events[-1]["event"] == "summary" and events[-1]["result"] == "once"
    states = sorted(t["state"] for t in only_task(cli))
    assert states == ["queued", "queued", "succeeded"]
    assert [e["event"] for e in events] == ["start", "step", "summary"]


def test_run_loop_drains_the_queue_and_exits_when_empty(tmp_path):
    cli, root = make(tmp_path)
    for k in "abc":
        cli.json("enqueue", str(task_json(root, k)))
    code, events = cli.events("run", "--exit-when-empty")
    assert code == 0 and events[-1]["result"] == "empty_queue"
    assert {t["state"] for t in only_task(cli)} == {"succeeded"}
    assert any(e.get("event") == "step" and "empty_queue" in e["reasons"] for e in events)


def test_state_survives_restart_between_invocations(tmp_path):
    cli, root = make(tmp_path, scenario={"usage_percent": 40})
    for k in "ab":
        cli.json("enqueue", str(task_json(root, k)))
    cli.json("run", "--once")
    st1 = cli.json("status")[1]
    assert st1["observation"]["windows"]["weekly"]["used_bp"] == 4000
    cli.json("run", "--once")  # a separate invocation: quota, clock and queue all come from disk
    st2 = cli.json("status")[1]
    assert st2["now"] > st1["now"]
    assert st2["observation"]["windows"]["weekly"]["used_bp"] == 8000
    assert st2["ledger"]["charged_bp"] == 8000 and st2["ledger"]["entries"] == 2
    assert st2["tasks"]["counts"] == {"succeeded": 2}


def test_worker_lock_prevents_a_second_worker(tmp_path):
    cli, root = make(tmp_path)
    cli.json("enqueue", str(task_json(root, "a")))
    from allowance_scheduler.core.lock import ExclusiveLock
    with ExclusiveLock(db_of(root)):
        code, out = cli.json("run", "--once")
        assert code == 4 and out["error"]["code"] == "worker_already_running"
        code, out = cli.json("reconcile", "x", "--evidence", str(root / "e.json"), "--reason", "r", "--proof-of-zero")
        assert code in (2, 4)


# ------------------------------------------------------------ reason codes


def test_reason_code_empty_queue(tmp_path):
    cli, root = make(tmp_path)
    code, ev = cli.events("run", "--once")
    step = ev[1]
    assert step["reasons"] == ["empty_queue"] and step["categories"] == ["empty_queue"]


def test_reason_code_disallowed_day(tmp_path):
    cli, root = make(tmp_path, policy={"allowed_days": [0]})
    cli.json("enqueue", str(task_json(root, "a")))
    code, ev = cli.events("run", "--once")
    step = ev[1]
    assert step["kind"] == "refuse" or step["kind"] == "wait"
    assert step["reasons"] == ["disallowed_day"] and step["categories"] == ["disallowed_day"]
    assert step["next_check_at"] > "2026-12-10"


def test_reason_code_insufficient_quota_by_window(tmp_path):
    scenario = {"windows": {"short": {"used_percent": 0}, "weekly": {"used_percent": 95}}}
    cli, root = make(tmp_path, scenario=scenario)
    cli.json("enqueue", str(task_json(root, "a")))
    code, ev = cli.events("run", "--once")
    step = ev[1]
    assert step["reasons"] == ["insufficient_window"] and step["categories"] == ["insufficient_quota_window"]
    assert step["blocking_windows"] == ["weekly"]
    st = cli.json("status")[1]
    assert st["decision"]["blocking_windows"] == ["weekly"] and st["categories"] == ["insufficient_quota_window"]


def test_reason_code_invalid_readings(tmp_path):
    scenario = {"read_failures": [{"from_s": 0, "until_s": 10**6, "kind": "invalid_value"}]}
    cli, root = make(tmp_path, scenario=scenario)
    cli.json("enqueue", str(task_json(root, "a")))
    code, ev = cli.events("run", "--once")
    step = ev[1]
    assert step["reasons"] == ["invalid_observation"] and step["categories"] == ["invalid_readings"]
    assert {t["state"] for t in only_task(cli)} == {"queued"}


def test_reason_code_dependencies_or_retry(tmp_path):
    cli, root = make(tmp_path, scenario={"turn_statuses": ["failed"]})
    cli.json("enqueue", str(task_json(root, "a")))
    cli.json("run", "--once")  # the turn fails; the retry is scheduled in the future
    code, ev = cli.events("run", "--once")
    step = ev[1]
    assert step["reasons"] == ["dependencies_or_retry"] and step["categories"] == ["dependencies_or_retry"]
    assert step["next_check_at"] is not None


def test_reason_code_unresolved_attempt_and_reconcile(tmp_path):
    cli, root = make(tmp_path, scenario={"usage_percent": 0})  # a zero meter delta is ambiguous: unsettled
    cli.json("enqueue", str(task_json(root, "a")))
    code, ev = cli.events("run", "--once")
    step = ev[1]
    assert step["kind"] == "outstanding" and step["categories"] == ["unresolved_attempt"]
    code, ev = cli.events("run", "--once")  # still outstanding, nothing is dispatched
    assert ev[1]["kind"] == "outstanding"
    st = cli.json("status")[1]
    assert "attempt_outstanding" in st["reasons"] and "unresolved_attempt" in st["categories"]
    assert st["outstanding_settlement"] and st["outstanding_settlement"][0]["status"] == "reserved"
    attempt_id = st["tasks"]["list"][0]["attempts"][0]["attempt_id"]
    # reconcile: evidence is required and validated
    ev_path = root / "evidence.json"
    assert cli.json("reconcile", attempt_id, "--evidence", str(ev_path), "--reason", "r", "--charge-bp", "100")[0] == 2
    ev_path.write_text(json.dumps({"summary": "no terminal status"}))
    code, out = cli.json("reconcile", attempt_id, "--evidence", str(ev_path), "--reason", "r", "--charge-bp", "100")
    assert code == 2 and out["error"]["code"] == "reconcile_invalid"
    ev_path.write_text(json.dumps({"terminal_status": "completed"}))
    code, out = cli.json("reconcile", "nope", "--evidence", str(ev_path), "--reason", "r", "--charge-bp", "100")
    assert code == 2 and out["error"]["code"] == "unknown_attempt"
    code, out = cli.json("reconcile", attempt_id, "--evidence", str(ev_path), "--reason", "provider history checked",
                         "--actor", "tester", "--charge-bp", "100")
    assert code == 0 and out["charged_bp"] == 100 and out["task_state"] == "succeeded"
    st = cli.json("status", "--all")[1]
    assert st["outstanding_settlement"] == [] and st["ledger"]["charged_bp"] == 100
    ev = Store(db_of(root)).all("SELECT actor, operation, reason FROM operator_event WHERE operation='reconcile'")
    assert [(e.actor, e.reason) for e in ev] == [("tester", "provider history checked")]
    # a second reconcile of the resolved attempt conflicts
    code, out = cli.json("reconcile", attempt_id, "--evidence", str(ev_path), "--reason", "again", "--charge-bp", "1")
    assert code == 4 and out["error"]["code"] == "reconcile_conflict"


def test_reconcile_requires_exactly_one_charge_option(tmp_path):
    cli, root = make(tmp_path)
    (root / "e.json").write_text("{}")
    assert cli.raw("reconcile", "a", "--evidence", str(root / "e.json"), "--reason", "r")[0] == 2
    assert cli.raw("reconcile", "a", "--evidence", str(root / "e.json"), "--reason", "r", "--proof-of-zero",
                   "--charge-bp", "1")[0] == 2


# ----------------------------------------------------- pause / resume / cancel


def test_pause_blocks_admission_resume_still_runs_checks_and_both_wake(tmp_path):
    cli, root = make(tmp_path)
    cli.json("enqueue", str(task_json(root, "a")))
    wake_file = root / "state" / "wake"
    seen = os.stat(wake_file).st_mtime_ns
    time.sleep(0.01)
    code, out = cli.json("pause", "--reason", "maintenance")
    assert code == 0 and out["paused"] is True and out["reasons"] == ["paused"]
    assert os.stat(wake_file).st_mtime_ns != seen
    code, ev = cli.events("run", "--once")
    assert ev[1]["reasons"] == ["paused"] and ev[1]["categories"] == ["paused"] and ev[1]["kind"] == "refuse"
    st = cli.json("status")[1]
    assert st["control"]["paused"] is True and "paused" in st["reasons"]
    seen = os.stat(wake_file).st_mtime_ns
    time.sleep(0.01)
    assert cli.json("resume")[1]["paused"] is False
    assert os.stat(wake_file).st_mtime_ns != seen
    # resume does not skip account and quota checks: bad readings still block
    cli2, _ = make(tmp_path / "other", scenario={"read_failures": [{"from_s": 0, "until_s": 10**6, "kind": "invalid_value"}]})
    cli2.json("enqueue", str(task_json(tmp_path / "other", "a")))
    cli2.json("pause")
    cli2.json("resume")
    assert cli2.events("run", "--once")[1][1]["categories"] == ["invalid_readings"]
    assert cli.events("run", "--once")[1][1]["task_state"] == "succeeded"
    events = Store(db_of(root)).all("SELECT operation, reason FROM operator_event WHERE operation LIKE 'paused=%'")
    assert [(e.operation, e.reason) for e in events] == [("paused=1", "maintenance"), ("paused=0", "resume")]


def test_pause_survives_restart_and_is_checked_by_dry_run(tmp_path):
    cli, root = make(tmp_path)
    cli.json("enqueue", str(task_json(root, "a")))
    cli.json("pause")
    code, out = cli.json("run", "--dry-run")
    assert out["reasons"] == ["paused"] and out["categories"] == ["paused"]


def test_cancel_waiting_task_unknown_task_and_wake(tmp_path):
    cli, root = make(tmp_path)
    tid = cli.json("enqueue", str(task_json(root, "a")))[1]["task_id"]
    seen = os.stat(root / "state" / "wake").st_mtime_ns
    time.sleep(0.01)
    code, out = cli.json("cancel", tid, "--reason", "not needed")
    assert code == 0 and out["state"] == "cancelled" and out["interruption_requested"] is False
    assert os.stat(root / "state" / "wake").st_mtime_ns != seen
    assert cli.json("cancel", "nope")[0] == 2
    assert [t["state"] for t in only_task(cli)] == ["cancelled"]
    code, ev = cli.events("run", "--once")
    assert ev[1]["reasons"] == ["empty_queue"]


def test_cancel_of_an_active_attempt_persists_an_interruption_request(tmp_path):
    cli, root = make(tmp_path, scenario={"usage_percent": 0})  # leaves the attempt outstanding and the task active
    tid = cli.json("enqueue", str(task_json(root, "a")))[1]["task_id"]
    cli.events("run", "--once")
    code, out = cli.json("cancel", tid)
    assert code == 0 and out["state"] == "active" and out["interruption_requested"] is True
    assert only_task(cli)[0]["cancel_requested"] is True


# -------------------------------------------------------------- migrate-policy


def outstanding_instance(tmp_path):
    cli, root = make(tmp_path, scenario={"usage_percent": 0})
    cli.json("enqueue", str(task_json(root, "a")))
    cli.events("run", "--once")
    st = cli.json("status")[1]
    return cli, root, st["tasks"]["list"][0]["attempts"][0]["attempt_id"]


def test_policy_changes_are_persisted_and_guarded_changes_need_migration(tmp_path):
    cli, root = make(tmp_path)
    cli.json("enqueue", str(task_json(root, "a")))
    cfg = cli.config
    # non-guarded change under a new label: applied as a new revision at run time
    edit_config(cfg, lambda c: c["policy"].update(revision="p2", reserves_bp={"short": 500, "weekly": 500}))
    assert cli.json("status")[1]["policy"]["config_policy_pending"] is True
    code, ev = cli.events("run", "--once")
    assert ev[0]["policy"] == "applied" and ev[0]["policy_revision"] == "p2"
    store = Store(db_of(root))
    assert [r.revision for r in store.all("SELECT revision FROM policy_revision ORDER BY seq")] == ["p1", "p2"]
    assert store.get_scope("default").policy_revision == "p2"
    assert {a.policy_revision for a in store.all("SELECT policy_revision FROM attempt")} == {"p2"}
    # same label, different content: refused
    edit_config(cfg, lambda c: c["policy"].update(reserves_bp={"short": 600, "weekly": 500}))
    code, out = cli.json("run", "--once")
    assert code == 3 and out["error"]["code"] == "policy_revision_content_changed"
    # timezone change is guarded even when idle: use migrate-policy
    edit_config(cfg, lambda c: c["policy"].update(revision="p3", timezone="UTC", reserves_bp={"short": 500, "weekly": 500}))
    code, out = cli.json("run", "--once")
    assert code == 3 and out["error"]["code"] == "policy_migration_required" and out["error"]["changed"] == ["timezone"]
    assert store.get_scope("default").policy_revision == "p2"  # nothing changed
    code, out = cli.json("migrate-policy", "--reason", "move to UTC", "--actor", "tester")
    assert code == 0 and out["status"] == "migrated" and out["changed"] == ["timezone"]
    assert out["ledger_cutover"]["rows_rewritten"] is False
    assert store.get_scope("default").policy_revision == "p3"
    ev = store.all("SELECT * FROM operator_event WHERE operation='policy_migration'")
    assert len(ev) == 1 and ev[0].actor == "tester"
    assert json.loads(ev[0].evidence_json)["ledger_cutover"]["day"]
    assert cli.json("migrate-policy", "--reason", "again")[1]["error"]["code"] == "nothing_to_migrate"
    assert cli.json("run", "--once")[0] == 0  # runs under p3
    store.close()


def test_migration_is_refused_with_an_outstanding_attempt_and_accepted_when_idle(tmp_path):
    cli, root, attempt_id = outstanding_instance(tmp_path)
    edit_config(cli.config, lambda c: c["policy"].update(revision="p2", timezone="UTC"))
    code, out = cli.json("run", "--once")
    assert code == 3 and out["error"]["code"] == "policy_migration_required"
    assert out["error"]["outstanding_attempts"] == [attempt_id]
    assert out["error"]["ledger_today"]["entries"] == 1
    code, out = cli.json("migrate-policy", "--reason", "tz")
    assert code == 3 and out["error"]["code"] == "attempts_outstanding"
    (root / "e.json").write_text(json.dumps({"terminal_status": "completed"}))
    assert cli.json("reconcile", attempt_id, "--evidence", str(root / "e.json"), "--reason", "r", "--charge-bp", "50")[0] == 0
    code, out = cli.json("migrate-policy", "--reason", "tz")
    assert code == 0 and out["ledger_cutover"]["charged_bp"] == 50 and out["ledger_cutover"]["entries"] == 1


def test_scope_identity_migration_moves_queued_work(tmp_path):
    cli, root = make(tmp_path)
    tid = cli.json("enqueue", str(task_json(root, "a")))[1]["task_id"]
    edit_config(cli.config, lambda c: c["policy"].update(revision="p2", scope_id="other"))
    assert cli.json("run", "--once")[1]["error"]["code"] == "policy_migration_required"
    assert cli.json("migrate-policy", "--reason", "new scope")[0] == 0
    store = Store(db_of(root))
    assert store.one("SELECT scope_id FROM task WHERE task_id=?", (tid,)).scope_id == "other"
    store.close()
    code, ev = cli.events("run", "--once")
    assert code == 0 and ev[1]["task_state"] == "succeeded"


# ----------------------------------------------------------------- shutdown


def test_sigterm_stops_an_idle_run_loop_cleanly(tmp_path):
    cli, root = make(tmp_path)
    env = {**os.environ, "PYTHONPATH": SRC}
    proc = subprocess.Popen([sys.executable, "-m", "allowance_scheduler.ops.cli", "--config", str(cli.config), "--json", "run"],
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env, cwd=str(tmp_path))
    try:
        first = json.loads(proc.stdout.readline())
        assert first["event"] == "start" and first["simulation"] is True
        time.sleep(0.3)
        proc.send_signal(signal.SIGTERM)
        out, err = proc.communicate(timeout=20)
    finally:
        if proc.poll() is None:
            proc.kill()
    assert proc.returncode == 0, err
    last = json.loads(out.strip().splitlines()[-1])
    assert last["event"] == "summary" and last["result"] == "stopped"
    store = Store(db_of(root))
    assert store.get_scope("default").stopped == 0  # a restart can admit work again
    store.close()
    assert cli.json("run", "--once")[0] == 0  # lock released


def test_sigkill_leaves_state_that_a_restart_recovers(tmp_path):
    cli, root = make(tmp_path)
    cli.json("enqueue", str(task_json(root, "a")))
    env = {**os.environ, "PYTHONPATH": SRC}
    proc = subprocess.Popen([sys.executable, "-m", "allowance_scheduler.ops.cli", "--config", str(cli.config), "--json", "run"],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, env=env, cwd=str(tmp_path))
    try:
        proc.stdout.readline()
        time.sleep(0.5)
        proc.kill()
        proc.wait(timeout=10)
    finally:
        if proc.poll() is None:
            proc.kill()
    code, ev = cli.events("run", "--once")
    assert code == 0
    assert {t["state"] for t in only_task(cli)} <= {"succeeded", "queued"}
    assert cli.json("status")[1]["outstanding_settlement"] == []


def test_stop_during_an_active_turn_interrupts_settles_and_clears_the_flag(tmp_path, monkeypatch):
    scenario = {"turn_duration_s": 500, "usage_percent": 1}
    cli, root = make(tmp_path, scenario=scenario)
    cli.json("enqueue", str(task_json(root, "a")))
    stop = threading.Event()
    reads = {"n": 0}
    original = simulation.ScenarioQuotaReader.read

    def read(self, scope_id, mapping_revision):
        reads["n"] += 1
        if reads["n"] == 6 and not stop.is_set():
            stop.set()
            time.sleep(0.3)  # let the shutdown watcher persist the stop request
        return original(self, scope_id, mapping_revision)

    monkeypatch.setattr(simulation.ScenarioQuotaReader, "read", read)
    code, ev = cli.events("run", stop_event=stop)
    assert code == 0 and ev[-1]["result"] == "stopped"
    store = Store(db_of(root))
    att = store.all("SELECT * FROM attempt")[0]
    assert att.terminal_status == "interrupted" and att.phase == "resolved"
    assert "stop_requested" in att.diagnostics_json
    assert store.get_scope("default").stopped == 0
    assert any(e.get("event") == "stopping" for e in ev)
    store.close()


# --------------------------------------------------------------------- wake


def test_wake_file_wakes_a_waiting_worker_and_stop_ends_the_wait(tmp_path):
    path = str(tmp_path / "w" / "wake")
    stop = threading.Event()
    waiter = Waiter(path, stop)
    waiter.mark_seen()
    result = {}
    t = threading.Thread(target=lambda: result.update(r=waiter.wait(30)))
    t.start()
    time.sleep(0.3)
    start = time.monotonic()
    wake(path)
    t.join(5)
    assert result["r"][0] == "wake" and time.monotonic() - start < 2
    waiter.mark_seen()
    t = threading.Thread(target=lambda: result.update(r=waiter.wait(30)))
    t.start()
    stop.set()
    t.join(5)
    assert result["r"][0] == "stop"
    stop.clear()
    assert Waiter(path, stop).wait(0.2)[0] == "timeout"


def test_enqueue_wakes_a_running_loop_before_its_next_scheduled_check(tmp_path):
    cli, root = make(tmp_path, scenario={"speed": 1})  # simulated time runs in real time: idle polls take 5 s
    stop = threading.Event()
    results = {}

    def run():
        results["r"] = cli.events("run", stop_event=stop)

    t = threading.Thread(target=run)
    t.start()
    time.sleep(1.0)  # the loop is now idle-waiting on an empty queue
    started = time.monotonic()
    cli.json("enqueue", str(task_json(root, "a")))
    deadline = started + 4.0  # well under the 5 s idle poll
    done = False
    while time.monotonic() < deadline and not done:
        time.sleep(0.1)
        s = Store(db_of(root))
        done = bool(s.all("SELECT 1 FROM task WHERE state='succeeded'"))
        s.close()
    stop.set()
    t.join(20)
    assert done, "the enqueue did not wake the loop early"
    assert results["r"][0] == 0


# ------------------------------------------------------------ stale stop flag


def _set_stopped(root: Path):
    s = Store(db_of(root))
    s.conn.execute("UPDATE scope SET stopped=1")
    s.close()


def test_resume_clears_a_stale_stopped_flag_and_records_what_it_cleared(tmp_path):
    cli, root = make(tmp_path)
    cli.json("enqueue", str(task_json(root, "a")))
    _set_stopped(root)
    assert "stopped" in cli.json("run", "--dry-run")[1]["reasons"]
    cli.json("pause")
    code, out = cli.json("resume")
    assert code == 0 and out["cleared"] == ["paused", "stopped"]
    st = cli.json("status")[1]
    assert st["control"] == {"paused": False, "stopped": False}
    assert cli.json("resume")[1]["cleared"] == []
    assert cli.events("run", "--once")[1][1]["task_state"] == "succeeded"


def test_run_clears_a_stopped_flag_left_by_a_killed_worker_and_dispatches(tmp_path):
    cli, root = make(tmp_path)
    cli.json("enqueue", str(task_json(root, "a")))
    env = {**os.environ, "PYTHONPATH": SRC}
    # Drain the queue in a separate worker process first so no attempt is left mid-flight.
    # Killing it during a turn would make the next `run --once` spend its single step on
    # recovering that attempt (correct behaviour, but it made this test racy).
    proc = subprocess.run([sys.executable, "-m", "allowance_scheduler.ops.cli", "--config", str(cli.config), "--json",
                           "run", "--exit-when-empty"],
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, cwd=str(tmp_path), timeout=60)
    assert proc.returncode == 0
    _set_stopped(root)  # what a worker killed after its stop watcher fired leaves behind
    cli.json("enqueue", str(task_json(root, "b")))
    assert "stopped" in cli.json("run", "--dry-run")[1]["reasons"]
    code, ev = cli.events("run", "--once")
    assert code == 0 and ev[0]["stale_stop_cleared"] is True and ev[1]["task_state"] == "succeeded"
    s = Store(db_of(root))
    assert s.get_scope("default").stopped == 0
    assert [e.operation for e in s.all("SELECT operation FROM operator_event WHERE operation='stale_stop_cleared'")] == ["stale_stop_cleared"]
    s.close()
