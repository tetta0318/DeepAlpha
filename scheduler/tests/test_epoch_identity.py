"""Regression from the 2026-12-09 supervised run: weekly resetsAt drifted by 1 s."""

from datetime import datetime, timezone
from decimal import Decimal

from allowance_scheduler.interfaces import QuotaObservation, WindowReading, same_epoch
from allowance_scheduler.policy import deepalpha_profile
from allowance_scheduler.settlement import SettlementConfig, evaluate

T = datetime(2026, 12, 10, 3, 0, tzinfo=timezone.utc)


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
        "short": WindowReading("short", Decimal(10), 1000, T.replace(hour=6), 300, "codex|300|1796838201"),
        "weekly": WindowReading("weekly", Decimal(weekly_pct), int(weekly_pct) * 100,
                                datetime.fromtimestamp(resets, timezone.utc), 10080, f"codex|10080|{resets}"),
    }
    return QuotaObservation(oid, "default", "1", at, at, 1.0, 1.0, w)


def test_settlement_charges_across_one_second_reset_drift():
    base = _obs("b", 20, 1797092109, T)
    post = _obs("p", 21, 1797092110, T.replace(minute=5))
    v = evaluate(deepalpha_profile(), SettlementConfig(), base, post, T.replace(minute=1))
    assert v.kind == "charge" and v.charged_bp == 100
