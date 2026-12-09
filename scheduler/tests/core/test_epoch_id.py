"""RF.5: `EpochId` identity, tolerance and storage encoding."""

import pytest

from allowance_scheduler.epoch import EpochId, from_storage, to_storage

A = EpochId("codex", 10080, 1797092109)


def test_reset_jitter_within_tolerance_is_the_same_epoch():
    assert A.same_as(EpochId("codex", 10080, 1797092109 + 120))
    assert A.same_as(EpochId("codex", 10080, 1797092109 - 1))
    assert not A.same_as(EpochId("codex", 10080, 1797092109 + 121))


def test_tolerance_is_adjustable():
    assert not A.same_as(EpochId("codex", 10080, 1797092109 + 10), tolerance_s=5)
    assert A.same_as(EpochId("codex", 10080, 1797092109 + 500), tolerance_s=600)


def test_different_duration_or_limit_is_a_different_epoch():
    assert not A.same_as(EpochId("codex", 300, 1797092109))
    assert not A.same_as(EpochId("other", 10080, 1797092109))
    assert not A.same_as(None)


def test_encode_decode_round_trip():
    assert A.encode() == "codex|10080|1797092109"
    assert EpochId.decode(A.encode()) == A
    assert from_storage(to_storage(A)) == A
    assert to_storage(None) is None and from_storage(None) is None


def test_decode_rejects_malformed_text():
    for bad in ("", "codex", "codex|x|1", "|1|2", "a|1|2|3"):
        with pytest.raises(ValueError):
            EpochId.decode(bad)


def test_legacy_string_is_kept_verbatim_and_matches_only_itself():
    legacy = from_storage("weekly@2026-12-10")
    assert legacy is not None and legacy.encode() == "weekly@2026-12-10"
    assert legacy.same_as(from_storage("weekly@2026-12-10"))
    assert not legacy.same_as(A)
