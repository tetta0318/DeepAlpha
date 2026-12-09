"""Estimate catalog, outcome samples, the overrun report and candidate replay."""

import json

import pytest
from support.cli_env import Cli, snapshot, task_json, write_instance

from allowance_scheduler.ops.estimates import (
    Catalog,
    CatalogError,
    build_catalog,
    estimates_report,
    parse_catalog,
    replay_catalog,
    summarize_key,
)
from allowance_scheduler.core.store import Store
from allowance_scheduler.workloads.registry import SliceDef

KEY = ("sim-notes", 1, "small", "sim-1", "gpt-sim/medium/default")


def make(tmp_path, scenario=None, **kw):
    return Cli(write_instance(tmp_path, scenario=scenario, **kw)), tmp_path


def run_tasks(cli, root, n, *, prefix="t", **kw):
    for i in range(n):
        cli.json("enqueue", str(task_json(root, f"{prefix}{i}", key=f"{prefix}{i}", **kw)))
    code, ev = cli.events("run", "--exit-when-empty")
    assert code == 0


def catalog_file(root, revision, estimates, name="catalog.json", extra=()):
    entries = [{"workload": "sim-notes", "workload_version": 1, "slice": "small", "quota_mapping": "sim-1",
                "execution_profile": "gpt-sim/medium/default", "estimates_bp": estimates}, *extra]
    p = root / name
    p.write_text(json.dumps({"catalog_revision": revision, "entries": entries}))
    return p


def samples(rows):
    return [{"workload_kind": KEY[0], "workload_version": 1, "slice_name": "small", "quota_mapping": "sim-1",
             "execution_profile": KEY[4], "estimate_bp": 50, "settlement_status": "settled", "concurrent_use": 0,
             "charged_bp": c, **extra} for c, extra in rows]


# ------------------------------------------------------------------- report


def test_repeated_overruns_suggest_a_raise_but_never_apply_it(tmp_path):
    cli, root = make(tmp_path, scenario={"usage_percent": 1})  # charge 100 bp against a 50 bp estimate
    run_tasks(cli, root, 3)
    code, rep = cli.json("estimates", "report")
    entry = next(k for k in rep["keys"] if k["slice"] == "small" and k["workload"] == "sim-notes")
    assert entry["samples"] == 3 and entry["overruns"] == 3 and entry["trustworthy_overruns"] == 3
    assert entry["current_estimate_bp"] == 50 and entry["max_charged_bp"] == 100
    assert entry["suggestion"]["kind"] == "raise" and entry["suggestion"]["suggested_bp"] == 100
    assert entry["suggestion"]["applied"] is False and rep["policy"]["unattended_decreases"] is False
    assert rep["suggestions"] == [entry]
    # nothing was applied: the persisted catalog and newly enqueued tasks still use 50 bp
    st = cli.json("status")[1]
    out = cli.json("enqueue", str(task_json(root, "later", key="later")))[1]
    assert out["slices"][0]["estimates_bp"]["weekly"] == 50 and out["catalog_revision"] == st["catalog_revision"]
    store = Store(root / "state" / "scheduler.db")
    assert len(store.all("SELECT * FROM estimate_catalog")) == 1
    store.close()


def test_samples_are_anonymized_and_recorded_once_per_attempt(tmp_path):
    cli, root = make(tmp_path)
    run_tasks(cli, root, 2)
    store = Store(root / "state" / "scheduler.db")
    rows = store.all("SELECT * FROM estimate_sample")
    assert len(rows) == 2
    blob = json.dumps([dict(r) for r in rows])
    ids = [r.task_id for r in store.all("SELECT task_id FROM task")] + [r.attempt_id for r in store.all("SELECT attempt_id FROM attempt")]
    assert not any(i in blob for i in ids) and "proj" not in blob
    assert set(rows[0]) == {"sample_id", "recorded_at", "workload_kind", "workload_version", "slice_name", "quota_mapping",
                            "execution_profile", "catalog_revision", "window_key", "estimate_bp", "charged_bp",
                            "settlement_status", "overrun", "concurrent_use", "claimed_at", "resolved_at"}
    store.close()


def test_reduction_needs_enough_trustworthy_samples_and_is_only_advisory(tmp_path):
    cli, root = make(tmp_path, scenario={"usage_percent": 0.1})  # 10 bp per turn against 50
    run_tasks(cli, root, 9)
    entry = next(k for k in cli.json("estimates", "report")[1]["keys"] if k["slice"] == "small" and k["samples"])
    assert entry["suggestion"]["kind"] == "none" and "9 of 10" in entry["suggestion"]["reason"]
    run_tasks(cli, root, 1, prefix="x")
    rep = cli.json("estimates", "report")[1]
    entry = next(k for k in rep["keys"] if k["slice"] == "small" and k["samples"])
    sug = entry["suggestion"]
    assert sug["kind"] == "reduce" and sug["suggested_bp"] == 20 and sug["applied"] is False and sug["requires_replay"]
    assert "caveat" in sug
    # known concurrent use removes samples from the trustworthy set
    code, out = cli.json("estimates", "mark-concurrent", "--since", "2026-12-10T00:00:00+00:00",
                         "--until", "2026-12-10T03:00:50+00:00", "--reason", "manual work in parallel")
    assert code == 0 and out["marked_samples"] >= 1
    entry = next(k for k in cli.json("estimates", "report")[1]["keys"] if k["slice"] == "small" and k["samples"])
    assert entry["excluded"]["concurrent_use"] >= 1 and entry["suggestion"]["kind"] == "none"


def test_exclusions_unknown_settlement_reconciled_and_concurrent():
    def row(charged, status="settled", concurrent=0):
        return {"workload_kind": "w", "workload_version": 1, "slice_name": "s", "quota_mapping": "m",
                "execution_profile": "e", "estimate_bp": 100, "charged_bp": charged, "settlement_status": status,
                "concurrent_use": concurrent}

    key = ("w", 1, "s", "m", "e")
    rows = [row(20)] * 10 + [row(500, "unavailable"), row(500, "reconciled"), row(500, concurrent=1)]
    s = summarize_key(key, rows, {"weekly": 100}, "weekly")
    assert s["trustworthy_samples"] == 10 and s["excluded"] == {"unknown_settlement": 1, "operator_reconciled": 1,
                                                                 "concurrent_use": 1}
    assert s["trustworthy_overruns"] == 0 and s["overruns"] == 2  # untrustworthy overruns are shown, not acted on
    assert s["suggestion"]["kind"] == "reduce" and s["suggestion"]["suggested_bp"] == 30
    # a single trustworthy overrun is not "repeated"; two are
    one = summarize_key(key, [row(20)] * 3 + [row(150)], {"weekly": 100}, "weekly")
    assert one["suggestion"]["kind"] == "none"
    two = summarize_key(key, [row(20)] * 3 + [row(150), row(205)], {"weekly": 100}, "weekly")
    assert two["suggestion"] == {"kind": "raise", "suggested_bp": 210, "applied": False,
                                 "reason": "2 trustworthy overruns (threshold 2)"}


def test_report_without_a_database_and_without_weekly_window(tmp_path):
    cli, root = make(tmp_path)
    code, rep = cli.json("estimates", "report")
    assert code == 0 and rep["suggestions"] == [] and rep["catalog_revision"].startswith("builtin-")
    cli2, _ = make(tmp_path / "n", policy={"weekly_window_key": None, "reserves_bp": {"short": 1000}})
    code, out = cli2.json("estimates", "report")
    assert code == 2 and out["error"]["code"] == "no_weekly_window"


# ------------------------------------------------------------------- replay


def test_replay_evaluates_candidates_on_recorded_samples_without_activating(tmp_path):
    cli, root = make(tmp_path, scenario={"usage_percent": 1})
    run_tasks(cli, root, 3)
    before = snapshot(root / "state" / "scheduler.db")
    low = catalog_file(root, "cand-low", {"short": 100, "weekly": 30}, "low.json")
    high = catalog_file(root, "cand-high", {"short": 100, "weekly": 120}, "high.json")
    code, rep = cli.json("estimates", "replay", str(low))
    k = rep["keys"][0]
    assert code == 0 and rep["activated"] is False and rep["samples_source"] == "recorded"
    assert k["current_estimate_bp"] == 50 and k["candidate_estimate_bp"] == 30
    assert k["overruns_current"] == 3 and k["overruns_candidate"] == 3 and k["verdict"] == "would_overrun"
    rep = cli.json("estimates", "replay", str(high))[1]
    assert rep["keys"][0]["verdict"] == "safe" and rep["keys"][0]["overruns_candidate"] == 0 and rep["safe"]
    assert rep["keys"][0]["capacity_change_bp"] == 50 - 120
    assert snapshot(root / "state" / "scheduler.db") == before  # nothing activated or recorded


def test_replay_on_synthetic_scenarios_needs_no_database(tmp_path):
    cli, root = make(tmp_path)
    cand = catalog_file(root, "cand", {"short": 100, "weekly": 40})
    s = root / "samples.json"
    s.write_text(json.dumps({"samples": samples([(30, {}), (35, {}), (60, {"concurrent_use": 1})])}))
    code, rep = cli.json("estimates", "replay", str(cand), "--samples", str(s))
    assert code == 0 and rep["samples_source"] == "synthetic"
    k = rep["keys"][0]
    assert k["trustworthy_samples"] == 2 and k["overruns_candidate"] == 0 and k["verdict"] == "safe"
    assert not (root / "state").exists()
    s.write_text(json.dumps({"samples": [{"charged_bp": 1}]}))
    assert cli.json("estimates", "replay", str(cand), "--samples", str(s))[1]["error"]["code"] == "samples_invalid"


def test_replay_function_flags_unsafe_candidates():
    rows = samples([(30, {}), (90, {})])
    cand = Catalog("c", {KEY: {"short": 100, "weekly": 60}})
    out = replay_catalog(rows, Catalog("cur", {KEY: {"short": 100, "weekly": 100}}), cand, "weekly")
    assert out["keys"][0]["verdict"] == "would_overrun" and out["safe"] is False


# ------------------------------------------------------------------ catalog


def test_catalog_revision_is_persisted_applies_to_new_tasks_and_labels_are_immutable(tmp_path):
    cli, root = make(tmp_path)
    cat = catalog_file(root, "est-2", {"short": 100, "weekly": 70})
    cfgp = cli.config
    data = json.loads(cfgp.read_text())
    data["estimate_catalog"] = "catalog.json"
    cfgp.write_text(json.dumps(data))
    out = cli.json("enqueue", str(task_json(root, "a")))[1]
    assert out["catalog_revision"] == "est-2" and out["slices"][0]["estimates_bp"] == {"short": 100, "weekly": 70}
    ev = cli.events("run", "--once")[1][0]
    assert ev["catalog_revision"] == "est-2"
    store = Store(root / "state" / "scheduler.db")
    assert [r.revision for r in store.all("SELECT revision FROM estimate_catalog ORDER BY activated_seq")] == ["est-2"]
    # same label, different content: refused
    catalog_file(root, "est-2", {"short": 100, "weekly": 60})
    code, out = cli.json("run", "--once")
    assert code == 3 and out["error"]["code"] == "estimate_catalog_content_changed"
    # a new revision with a lower estimate is an explicit operator action and is recorded as a decrease
    catalog_file(root, "est-3", {"short": 100, "weekly": 40})
    cli.json("run", "--once")
    events = store.all("SELECT evidence_json FROM operator_event WHERE operation='estimate_catalog' ORDER BY id")
    assert json.loads(events[-1].evidence_json)["decreases"] == ["sim-notes@1/small/sim-1/gpt-sim/medium/default"]
    store.close()


def test_catalog_validation():
    with pytest.raises(CatalogError):
        parse_catalog({"catalog_revision": "x", "entries": [{"workload": "w"}]})
    with pytest.raises(CatalogError):
        parse_catalog({"catalog_revision": "x", "entries": [
            {"workload": "w", "workload_version": 1, "slice": "s", "quota_mapping": "m", "execution_profile": "e",
             "estimates_bp": {"weekly": 0}}]})
    sd = {"s": SliceDef("s", {"short": 1, "weekly": 1}, 10, "x")}
    cat = Catalog("x", {("w", 1, "nope", "m", "e"): {"short": 1, "weekly": 1}})
    with pytest.raises(CatalogError):
        build_catalog({("w", 1): sd}, "m", "e", ["short", "weekly"], cat)
    with pytest.raises(CatalogError):  # an estimate must cover every governing window
        build_catalog({("w", 1): sd}, "m", "e", ["short", "weekly"], Catalog("x", {("w", 1, "s", "m", "e"): {"weekly": 5}}))
    # entries for another mapping or execution profile are kept but inactive
    built, slices = build_catalog({("w", 1): sd}, "m", "e", ["short", "weekly"],
                                  Catalog("x", {("w", 1, "s", "other", "e"): {"short": 9, "weekly": 9}}))
    assert slices[("w", 1)]["s"].estimates_bp == {"short": 1, "weekly": 1} and ("w", 1, "s", "other", "e") in built.entries


def test_catalog_with_an_unknown_slice_is_an_invalid_configuration(tmp_path):
    cli, root = make(tmp_path)
    p = catalog_file(root, "bad", {"short": 1, "weekly": 1}, extra=[
        {"workload": "sim-notes", "workload_version": 1, "slice": "ghost", "quota_mapping": "sim-1",
         "execution_profile": "gpt-sim/medium/default", "estimates_bp": {"short": 1, "weekly": 1}}])
    data = json.loads(cli.config.read_text())
    data["estimate_catalog"] = "catalog.json"
    cli.config.write_text(json.dumps(data))
    code, out = cli.json("enqueue", str(task_json(root, "a")))
    assert code == 2 and out["error"]["code"] == "invalid_config"
    assert estimates_report([], None, "weekly")["keys"] == []
