"""End to end through the CLI (`--fake-provider`): idle -> kickstart -> wait -> tail -> reset -> idle -> kickstart."""

import json
from datetime import datetime, timedelta, timezone

from support.cli_env import Cli, task_json, write_instance

from allowance_scheduler.core.store import Store

SCENARIO = {
    "speed": 1000000, "turn_duration_s": 30, "usage_percent": 1,
    "idle_short_window": True, "short_window_s": 7200,  # a window opened by usage lasts 2 hours
    "windows": {"short": {"idle": True}, "weekly": {"resets_in_s": 60 * 3600}},  # idle short; weekly: 60h left
}
POLICY = {"run_before_weekly_reset_hours": 72, "short_tail_minutes": 30, "kickstart": True,
          "short_reset_margin_s": 60}


def run_events(cli: Cli, *args: str):
    code, out, err = cli.raw("--json", "run", "--exit-when-empty", *args, environ={})
    assert code == 0, err
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def dispatches(root, since_id=0):
    """Persisted dispatch decisions (id, reasons, task id, time) after `since_id`."""
    store = Store(root / "state" / "scheduler.db", readonly=True)
    try:
        rows = store.all("SELECT id, at, reasons_json, task_id FROM decision WHERE action='dispatch' AND id>? ORDER BY id",
                         (since_id,))
        return [{"id": r.id, "at": datetime.fromisoformat(r.at), "reasons": json.loads(r.reasons_json),
                 "task_id": r.task_id} for r in rows]
    finally:
        store.close()


def test_idle_kickstart_wait_tail_reset_idle(tmp_path):
    cli = Cli(write_instance(tmp_path, scenario=SCENARIO, policy=POLICY))
    for name in ("a", "b", "c"):
        assert cli.json("enqueue", str(task_json(tmp_path, name, slices=("small",), topic=name)), environ={})[0] == 0

    # 1. idle at the start: exactly one task is kickstarted, the rest wait for the tail of the new window
    events = run_events(cli)
    steps = [e for e in events if e.get("event") == "step"]
    reasons = [r for s in steps for r in s["reasons"]]
    assert "before_short_tail" in reasons  # waited for the tail after the kickstart
    first_run = dispatches(tmp_path)
    kicks = [d for d in first_run if "kickstart" in d["reasons"]]
    assert len(kicks) == 1 and kicks[0]["task_id"] is not None  # one of the small tasks, not a built-in turn
    assert events[0]["event"] == "start"
    st = cli.json("status", "--all", environ={})[1]
    states = [t["state"] for t in st["tasks"]["list"]]
    assert states == ["succeeded"] * 3  # the remaining two ran inside the tail, then the queue emptied
    assert st["policy"]["kickstart_state"]["count"] == 1 and st["policy"]["kickstart_state"]["fired"] is False
    # tail dispatches happened late: the two later attempts started in the last 30 minutes of the 2h window
    start = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)
    tail = [d for d in first_run if "dispatchable" in d["reasons"]]
    assert len(tail) == 2
    # the window opened when the kickstart turn finished (~30 s) and lasts 2 h: the tail is minutes 90..120
    assert all(start + timedelta(minutes=90) <= d["at"] < start + timedelta(minutes=121) for d in tail)
    sim_now = datetime.fromisoformat(events[-1]["simulated_now"])

    # 2. the short window resets while the scheduler is idle; a later task meets an idle window again
    state_path = tmp_path / "state" / "sim_state.json"
    saved = json.loads(state_path.read_text())
    saved["now"] = (sim_now + timedelta(hours=1)).isoformat()  # past the reset: the window is idle again
    state_path.write_text(json.dumps(saved))
    big = task_json(tmp_path, "d", slices=("large",), topic="d")  # 400 bp: over the kickstart limit
    assert cli.json("enqueue", str(big), environ={})[0] == 0
    run_events(cli)
    kicks2 = [d for d in dispatches(tmp_path, first_run[-1]["id"]) if "kickstart" in d["reasons"]]
    assert len(kicks2) == 1 and kicks2[0]["task_id"] is None  # the built-in window-kickstart turn
    st = cli.json("status", "--all", environ={})[1]
    assert st["policy"]["kickstart_state"]["count"] == 2
    internal = st["policy"]["kickstart_state"]["recent"]
    assert [(k["kind"], k["state"]) for k in internal] == [("kickstart", "succeeded")]
    assert internal[0]["workload"] == "window-kickstart v1"
    listed = [t["task_id"] for t in st["tasks"]["list"]]
    assert internal[0]["task_id"] not in listed and st["tasks"]["counts"] == {"succeeded": 4}
    assert [t["state"] for t in st["tasks"]["list"]] == ["succeeded"] * 4


def test_empty_queue_never_kickstarts_through_the_cli(tmp_path):
    cli = Cli(write_instance(tmp_path, scenario=SCENARIO, policy=POLICY))
    code, out = cli.json("run", "--once", environ={})
    assert code == 0 and out["last_step"]["reasons"] == ["empty_queue"]
    st = cli.json("status", environ={})[1]
    assert st["policy"]["kickstart_state"]["count"] == 0


def test_kickstart_is_not_sent_outside_the_run_period_through_the_cli(tmp_path):
    scenario = {**SCENARIO, "windows": {"short": {"idle": True}, "weekly": {"resets_in_s": 100 * 3600}}}
    cli = Cli(write_instance(tmp_path, scenario=scenario, policy=POLICY))
    cli.json("enqueue", str(task_json(tmp_path, "a")), environ={})
    code, out = cli.json("run", "--once", environ={})
    assert out["last_step"]["reasons"] == ["outside_run_period"]
    assert out["last_step"]["next_check_at"] == "2026-12-11T07:00:00+00:00"  # 100h - 72h = 28h after the start
