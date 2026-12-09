from datetime import datetime, timezone
from decimal import Decimal

import pytest

from allowance_scheduler.interfaces import (
    FakeClock,
    QuotaObservation,
    WindowReading,
    delta_bp_ceil,
    percent_to_bp_ceil,
)

T0 = datetime(2026, 12, 10, 0, 0, tzinfo=timezone.utc)


def test_percent_to_bp_rounds_up():
    assert percent_to_bp_ceil(Decimal("65")) == 6500
    assert percent_to_bp_ceil(Decimal("65.001")) == 6501
    assert percent_to_bp_ceil(Decimal("0")) == 0


def test_delta_subtracts_exact_decimals_first():
    assert delta_bp_ceil(Decimal("10.004"), Decimal("10.015")) == 2
    assert delta_bp_ceil(Decimal("10"), Decimal("10")) == 0


def test_reading_rejects_inconsistent_bp():
    with pytest.raises(ValueError):
        WindowReading("weekly", Decimal("1.5"), 150 - 1, T0, 10080, "e")


def test_observation_requires_utc_and_matching_keys():
    r = WindowReading("weekly", Decimal("1"), 100, T0, 10080, "e")
    with pytest.raises(ValueError):
        QuotaObservation("o", "s", "m", T0, T0, 1.0, 2.0, {"short": r})
    with pytest.raises(ValueError):
        QuotaObservation("o", "s", "m", datetime(2026, 1, 1), T0, 1.0, 2.0, {"weekly": r})


def test_fake_clock_advances_both_bases():
    c = FakeClock(T0)
    c.advance(5)
    assert (c.now() - T0).total_seconds() == 5
    assert c.monotonic() == 1005.0
