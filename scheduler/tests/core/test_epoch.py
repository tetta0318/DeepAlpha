"""Regression from the 2026-12-09 supervised run: weekly resetsAt drifted by 1 s."""

from datetime import datetime, timezone
from decimal import Decimal

from allowance_scheduler.epoch import from_storage as E
from allowance_scheduler.interfaces import QuotaObservation, WindowReading
from allowance_scheduler.core.policy import deepalpha_profile
from allowance_scheduler.core.settlement import SettlementConfig, evaluate

T = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)


def same_epoch(a, b):
    return a is not None and E(a).same_as(E(b))


def test_same_epoch_tolerates_reset_jitter():
    assert same_epoch("codex|10080|1797092109", "codex|10080|1797092110")
    assert same_epoch("codex|10080|1797092109", "codex|10080|1797092229")
    assert not same_epoch("codex|10080|1797092109", "codex|10080|1797092230")
    assert not same_epoch("codex|10080|1797092109", "codex|300|1797092109")
    assert not same_epoch("codex|10080|1797092109", "other|10080|1797092109")
    assert not same_epoch(None, "codex|10080|1")
    assert same_epoch("weekly|w1|x", "weekly|w1|x") and not same_epoch("weekly|w1|x", "weekly|w2|x")


def _obs(oid, weekly_pct, resets, at):
    w = {
        "short": WindowReading("short", Decimal(10), 1000, T.replace(hour=6), 300, E("codex|300|1796838201")),
        "weekly": WindowReading("weekly", Decimal(weekly_pct), int(weekly_pct) * 100,
                                datetime.fromtimestamp(resets, timezone.utc), 10080, E(f"codex|10080|{resets}")),
    }
    return QuotaObservation(oid, "default", "1", at, at, 1.0, 1.0, w)


def test_settlement_charges_across_one_second_reset_drift():
    base = _obs("b", 20, 1797092109, T)
    post = _obs("p", 21, 1797092110, T.replace(minute=5))
    v = evaluate(deepalpha_profile(), SettlementConfig(), base, post, T.replace(minute=1))
    assert v.kind == "charge" and v.charged_bp == 100


def _obs2(oid, short_pct, weekly_pct, at, short_resets=1796838201):
    w = {
        "short": WindowReading("short", Decimal(short_pct), int(short_pct) * 100,
                               datetime.fromtimestamp(short_resets, timezone.utc), 300, E(f"codex|300|{short_resets}")),
        "weekly": WindowReading("weekly", Decimal(weekly_pct), int(weekly_pct) * 100,
                                datetime.fromtimestamp(1797092109, timezone.utc), 10080, E("codex|10080|1797092109")),
    }
    return QuotaObservation(oid, "default", "1", at, at, 1.0, 1.0, w)


def test_live_case_short_moved_weekly_flat_charges_precision_bound():
    base, post = _obs2("b", 57, 20, T), _obs2("p", 58, 20, T.replace(minute=5))
    v = evaluate(deepalpha_profile(), SettlementConfig(), base, post, T.replace(minute=1))
    assert (v.kind, v.charged_bp, v.reason) == ("charge", 100, "zero_delta_precision_bound")


def test_nothing_moved_stays_ambiguous():
    base, post = _obs2("b", 57, 20, T), _obs2("p", 57, 20, T.replace(minute=5))
    assert evaluate(deepalpha_profile(), SettlementConfig(), base, post, T.replace(minute=1)).kind == "wait"


def test_short_window_reset_is_not_reflection_evidence():
    base, post = _obs2("b", 57, 20, T), _obs2("p", 3, 20, T.replace(minute=5), short_resets=1796856201)
    assert evaluate(deepalpha_profile(), SettlementConfig(), base, post, T.replace(minute=1)).kind == "wait"


def test_strict_mode_restored_with_none():
    base, post = _obs2("b", 57, 20, T), _obs2("p", 58, 20, T.replace(minute=5))
    cfg = SettlementConfig(zero_delta_precision_bound_bp=None)
    assert evaluate(deepalpha_profile(), cfg, base, post, T.replace(minute=1)).kind == "wait"


def test_worker_settles_small_turn_at_precision_bound(tmp_path):
    from support.core_env import Env, req
    env = Env(tmp_path, usage=0)
    env.executor.usage_percent = 0
    orig = env.executor.apply_usage

    def short_only():
        before = len(env.quota.events)
        orig()
        if any(t.usage_applied for t in env.executor.turns.values()) and not env.quota.events[before:] \
                and not getattr(env, "_added", False):
            env._added = True
            env.quota.add_usage(1, keys=("short",))
    env.quota.pre_read.remove(orig)
    env.quota.pre_read.append(short_only)
    tid = env.queue.enqueue(req()).task_id
    env.worker().run_once()
    assert env.task(tid).state == "succeeded"
    assert [row["charged_bp"] for row in env.ledger()] == [100]
