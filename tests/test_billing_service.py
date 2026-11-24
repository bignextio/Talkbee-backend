"""Pure integer and billing-interval boundary tests."""
from datetime import datetime, timedelta, timezone

import pytest

from app.services.billing_service import calculate_call_charge, eligible_intervals, scheduled_interval_at


@pytest.mark.parametrize(
    ("rate", "expected"),
    [
        (10, {"caller_charge": 10, "host_earnings": 5, "platform_revenue": 5}),
        (9, {"caller_charge": 9, "host_earnings": 4, "platform_revenue": 5}),
        (11, {"caller_charge": 11, "host_earnings": 5, "platform_revenue": 6}),
        (1, {"caller_charge": 1, "host_earnings": 0, "platform_revenue": 1}),
    ],
)
def test_call_split_uses_only_integer_coin_units(rate, expected):
    split = calculate_call_charge(rate)
    assert split == expected
    assert split["caller_charge"] == split["host_earnings"] + split["platform_revenue"]
    assert all(type(value) is int for value in split.values())


@pytest.mark.parametrize("rate", [0, -1, True, 1.5])
def test_call_split_rejects_invalid_rates(rate):
    with pytest.raises(ValueError):
        calculate_call_charge(rate)


@pytest.mark.parametrize(("seconds", "expected"), [(30, 1), (59, 1), (60, 2), (90, 2), (120, 3), (150, 3), (180, 4)])
def test_started_interval_schedule(seconds, expected):
    connected_at = datetime(2026, 11, 18, 10, 30, tzinfo=timezone.utc)
    assert eligible_intervals(connected_at, connected_at + timedelta(seconds=seconds)) == expected
    assert scheduled_interval_at(connected_at, expected - 1) <= connected_at + timedelta(seconds=seconds)
    assert scheduled_interval_at(connected_at, expected) > connected_at + timedelta(seconds=seconds)


def test_no_interval_before_connected_time():
    connected_at = datetime(2026, 11, 18, 10, 30, tzinfo=timezone.utc)
    assert eligible_intervals(connected_at, connected_at - timedelta(microseconds=1)) == 0


def test_interval_helpers_require_timezone_aware_timestamps():
    with pytest.raises(ValueError, match="timezone-aware"):
        eligible_intervals(datetime(2026, 1, 1), datetime.now(timezone.utc))
