"""Utilization metrics from the store (`scheduler status --metrics`)."""

from support.cli_env import Cli, task_json, write_instance


def make(tmp_path, scenario=None, **kw):
    return Cli(write_instance(tmp_path, scenario=scenario, **kw)), tmp_path


def enqueue(cli, root, name, **kw):
    return cli.json("enqueue", str(task_json(root, name, key=name, **kw)))[1]["task_id"]


def metrics(cli, *extra):
    code, st = cli.json("status", "--metrics", *extra)
    assert code == 0
    return st["metrics"]


def test_completed_tasks_checkpoints_failures_and_time_split(tmp_path):
    cli, root = make(tmp_path, scenario={"turn_statuses": ["completed", "failed"]})
    enqueue(cli, root, "multi", steps=3)  # two validated checkpoints, then completion
    enqueue(cli, root, "single", kind="sim-report", priority=0)
    cli.events("run", "--exit-when-empty")
    m = metrics(cli)
    assert m["tasks"]["completed"] == 2 and m["tasks"]["failed"] == 0
    att = m["attempts"]
    assert att["validated_checkpoints"] == 2 and att["validated_completions"] == 2
    assert att["failed_or_interrupted_turns"] == 1  # the second scripted turn failed and was retried
    assert att["started_turns"] == 5
    t = m["time_s"]
    assert t["active_turn"] == 150.0 and t["settlement"] > 0 and t["dispatch_gap"] == 0.0
    assert t["runnable_with_fitting_budget"] == 150.0
    assert m["settlements"]["ledger_by_status"] == {"settled": 5}
    assert m["allowance_left"]["weekly"]["left_bp"] == 10000 - 500
    assert m["allowance_left"]["weekly"]["usable_bp"] == 10000 - 500 - 1000


def test_time_blocked_by_readings_is_separate_from_time_blocked_by_quota(tmp_path):
    scenario = {"speed": 100000, "read_failures": [{"from_s": 0, "until_s": 3600, "kind": "invalid_value"}]}
    cli, root = make(tmp_path, scenario=scenario)
    enqueue(cli, root, "a")
    cli.events("run", "--exit-when-empty")
    m = metrics(cli)
    t = m["time_s"]
    assert 3000 <= t["blocked_by_readings"] <= 4300  # backoff jitter can overshoot the window by one wait
    assert t["blocked_by_quota"] == 0 and t["blocked_by_readings_by_reason"].keys() == {"invalid_observation"}
    assert m["decisions"]["by_category"]["invalid_readings"] >= 5
    assert m["tasks"]["completed"] == 1

    scenario = {"speed": 100000, "windows": {"short": {"used_percent": 0, "resets_in_s": 10**6}, "weekly": {"used_percent": 95, "resets_in_s": 7200}},
                "resets": [{"at_s": 7200, "window": "weekly", "used_percent": 0, "resets_in_s": 432000}]}
    cli2, root2 = make(tmp_path / "q", scenario=scenario)
    enqueue(cli2, root2, "a")
    cli2.events("run", "--exit-when-empty")
    m2 = metrics(cli2)
    t2 = m2["time_s"]
    assert 6000 <= t2["blocked_by_quota"] <= 7300 and t2["blocked_by_readings"] < 400
    assert t2["runnable_but_every_slice_too_large"] == t2["blocked_by_quota"]
    assert m2["tasks"]["completed"] == 1


def test_skipped_candidates_and_runnable_but_every_slice_too_large_report(tmp_path):
    scenario = {"windows": {"short": {"used_percent": 0}, "weekly": {"used_percent": 88}}}  # 200 bp of headroom
    cli, root = make(tmp_path, scenario=scenario)
    enqueue(cli, root, "big", priority=90, slices=["large"])  # needs 300 bp
    enqueue(cli, root, "small", priority=10, slices=["small"])  # needs 50 bp
    cli.events("run", "--once")
    m = metrics(cli)
    assert m["tasks"]["completed"] == 1
    assert m["skipped_candidates"]["by_reason"]["insufficient_window"] >= 1
    assert m["skipped_candidates"]["skipped_for_lower_ranked_dispatch"] == 1
    # the high-priority task is still runnable but its only slice is too large: reported explicitly
    cli.events("run", "--once")
    m = metrics(cli)
    rep = m["runnable_every_slice_too_large"]
    assert rep["reported"] is True and rep["blocking_reasons"] == ["insufficient_window"]
    task = rep["tasks"][0]
    assert task["smallest_slice"] == "large" and task["windows"]["weekly"]["fits"] is False
    assert task["windows"]["weekly"]["headroom_bp"] < task["windows"]["weekly"]["estimate_bp"]
    assert m["decisions"]["too_large_decisions"] >= 1


def test_reserve_crossing_is_counted(tmp_path):
    scenario = {"external_usage": [{"at_s": 10, "percent": 91, "windows": ["weekly"]}]}  # crosses the 10% reserve mid-turn
    cli, root = make(tmp_path, scenario=scenario)
    enqueue(cli, root, "a")
    cli.events("run", "--once")
    m = metrics(cli)
    assert m["reserve_crossings"] == {"total": 1, "by_reason": {"reserve_reached": 1}}
    assert m["attempts"]["failed_or_interrupted_turns"] == 1


def test_unresolved_settlements_are_listed(tmp_path):
    cli, root = make(tmp_path, scenario={"usage_percent": 0})
    enqueue(cli, root, "a")
    cli.events("run", "--once")
    m = metrics(cli)
    out = m["settlements"]["outstanding"]
    assert len(out) == 1 and out[0]["settlement_state"] == "unsettled"
    assert m["settlements"]["ledger_by_status"] == {"reserved": 1}


def test_metrics_since_filter_and_json_stability(tmp_path):
    cli, root = make(tmp_path)
    enqueue(cli, root, "a")
    cli.events("run", "--exit-when-empty")
    m = metrics(cli)
    assert set(m) == {"since", "tasks", "attempts", "time_s", "decisions", "skipped_candidates", "reserve_crossings",
                      "settlements", "allowance_left", "latest_observation_kind", "runnable_every_slice_too_large"}
    assert set(m["time_s"]) == {"active_turn", "settlement", "dispatch_gap", "runnable_with_fitting_budget",
                                "blocked_by_quota", "blocked_by_readings", "blocked_by_readings_by_reason",
                                "runnable_but_every_slice_too_large", "waiting_by_category"}
    later = metrics(cli, "--since", "2030-01-01T00:00:00+00:00")
    assert later["attempts"]["started_turns"] == 0 and later["decisions"]["total"] == 0
    code, out = cli.json("status", "--metrics", "--since", "garbage")
    assert code == 2 and out["error"]["code"] == "invalid_since"
