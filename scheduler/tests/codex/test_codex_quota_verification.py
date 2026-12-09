"""Independent Phase 0 checks shaped on the 2026-12-09 live read (values synthetic)."""

from datetime import datetime, timezone

from allowance_scheduler.codex.quota import QuotaMapping, normalize_rate_limits
from allowance_scheduler.epoch import EpochId
from allowance_scheduler.interfaces import QuotaFailureKind, QuotaObservation, QuotaReadFailure

T = datetime(2026, 12, 9, 14, 34, 37, tzinfo=timezone.utc)
MAP = QuotaMapping("codex-0.163.0-r1", "codex", {"short": 300, "weekly": 10080})


def bucket(primary, secondary):
    return {"limitId": "codex", "planType": "plus", "primary": primary, "secondary": secondary,
            "credits": {"hasCredits": False, "unlimited": False, "balance": "0"}}


def resp(b, *, ordinary=True, by_id=True):
    return {"rateLimits": b, "rateLimitsByLimitId": {"codex": b} if by_id else None,
            "ordinaryUsageAllowed": ordinary, "accountId": "acct-secret"}


def norm(r):
    return normalize_rate_limits(r, MAP, scope_id="s", requested_at=T, received_at=T,
                                 requested_mono=1.0, received_mono=2.0, observation_id="o")


SHORT = {"usedPercent": 57, "windowDurationMins": 300, "resetsAt": 1796838201}
WEEK = {"usedPercent": 20, "windowDurationMins": 10080, "resetsAt": 1797092109}


def test_live_shape_normalizes():
    o = norm(resp(bucket(SHORT, WEEK)))
    assert isinstance(o, QuotaObservation)
    assert o.windows["short"].used_bp == 5700 and o.windows["weekly"].used_bp == 2000
    assert o.windows["weekly"].epoch_id == EpochId("codex", 10080, 1797092109)
    assert "acct-secret" not in repr(o)


def test_slot_swap_is_equivalent():
    a, b = norm(resp(bucket(SHORT, WEEK))), norm(resp(bucket(WEEK, SHORT)))
    assert a.windows == b.windows


def test_compat_only_rejected_by_default():
    f = norm(resp(bucket(SHORT, WEEK), by_id=False))
    assert isinstance(f, QuotaReadFailure) and f.kind is QuotaFailureKind.MAPPING_MISMATCH


def test_missing_weekly_is_not_unused():
    f = norm(resp(bucket(SHORT, None)))
    assert isinstance(f, QuotaReadFailure) and f.kind is QuotaFailureKind.MISSING_WINDOW


def test_ordinary_false_blocks_and_null_is_recorded():
    f = norm(resp(bucket(SHORT, WEEK), ordinary=False))
    assert isinstance(f, QuotaReadFailure) and f.kind is QuotaFailureKind.INSUFFICIENT_ALLOWANCE
    o = norm(resp(bucket(SHORT, WEEK), ordinary=None))
    assert o.evidence["ordinary_usage_allowed"] is None
