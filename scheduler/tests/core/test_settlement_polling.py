"""Settlement polls to the deadline and charges the maximum positive same-epoch delta."""

from datetime import timedelta
from decimal import Decimal

from support.core_env import Env, req

from allowance_scheduler.core.settlement import SettlementConfig
from allowance_scheduler.sim.fakes import CrashAt


def settled(e):
    return [x for x in e.ledger() if x.status == "settled"]


def test_early_settle_after_stable_reads(tmp_path):
    e = Env(tmp_path, settlement=SettlementConfig(early_settle_stable_reads=2))
    e.queue.enqueue(req())
    e.worker().run_once()
    assert settled(e)[0].charged_bp == 100
    assert e.clock.now() < e.quota.resets["short"]
    # stable after two reads: far less than the 60 s deadline elapsed after the turn ended
    assert (e.clock.now() - (e.quota.events[0][0])).total_seconds() < 20


def test_default_waits_out_deadline(tmp_path):
    e = Env(tmp_path)
    e.queue.enqueue(req())
    e.worker().run_once()
    assert (e.clock.now() - e.quota.events[0][0]).total_seconds() >= 60


def test_regression_keeps_max_and_records_evidence(tmp_path):
    e = Env(tmp_path)
    t = e.queue.enqueue(req())
    state = {"done": False}
    orig = e.quota.read

    def read(scope, rev):
        end = e.quota.events[0][0] if e.quota.events else None
        if end is not None and not state["done"] and e.clock.now() >= end + timedelta(seconds=30):
            state["done"] = True
            e.quota.events = [(at, k, p) for at, k, p in e.quota.events if k != "weekly"]
            e.quota.add_usage(Decimal("0.5"), keys=("weekly",))
        return orig(scope, rev)

    e.quota.read = read
    e.worker().run_once()
    led = settled(e)[0]
    assert led.charged_bp == 100 and "regressed_readings_bp" in led.evidence_json
    assert e.task(t.task_id).state == "succeeded"


def test_epoch_change_during_polling_is_unsettled(tmp_path):
    e = Env(tmp_path)
    e.queue.enqueue(req())
    # usage visible first, then the weekly window resets 20 s later
    reset_at = {}

    def arm():
        reset_at["t"] = e.clock.now() + timedelta(seconds=20)

    orig = e.quota.read

    def read(scope, rev):
        if "t" in reset_at and e.clock.now() >= reset_at["t"] and not reset_at.get("done"):
            reset_at["done"] = True
            e.quota.reset_weekly()
        return orig(scope, rev)

    e.quota.read = read
    w = e.worker(crash_hook=CrashAt("after_result_save", action=arm))
    r = w.run_once()
    assert r.reasons == ("epoch_changed",)
    assert e.ledger()[0].status == "reserved"
