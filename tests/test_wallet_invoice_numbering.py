"""Pure provisional policy checks, including the India midnight boundary."""

from dataclasses import FrozenInstanceError
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app.services.wallet_invoice_numbering_service import (
    NumberingPolicy, financial_year, format_invoice_number,
)


POLICY = NumberingPolicy(issuer_scope="test-issuer", series="EMT")
ISSUE = datetime(2026, 4, 1, tzinfo=timezone.utc)


def test_policy_is_immutable():
    with pytest.raises(FrozenInstanceError):
        POLICY.series = "XYZ"


@pytest.mark.parametrize("issuer", [
    None, True, 1, "", " ", "Issuer", "-a", "a-", "a--b", "a.b", "a/b", "a_b",
    "a\n", "a b", "é", "a" * 129,
])
def test_invalid_issuer(issuer):
    with pytest.raises(ValueError):
        NumberingPolicy(issuer_scope=issuer, series="EMT")


@pytest.mark.parametrize("series", [
    None, True, 1, "", " EMT", "EMT ", "emt", "EmT", "A/B", "A-B", "A_B",
    "I", "O", "L", "A0", "A1", "Ａ", "A\n", "ABCDEF",
])
def test_invalid_series(series):
    with pytest.raises(ValueError):
        NumberingPolicy(issuer_scope="test", series=series)


@pytest.mark.parametrize("value", [None, "2026-04-01", 0, datetime(2026, 4, 1)])
def test_invalid_issue_time(value):
    with pytest.raises(ValueError):
        financial_year(value)


@pytest.mark.parametrize("instant,expected", [
    ("2026-03-31T23:59:59.999999+05:30", "2025-2026"),
    ("2026-04-01T00:00:00+05:30", "2026-2027"),
    ("2026-03-31T18:29:59.999999+00:00", "2025-2026"),
    ("2026-03-31T18:30:00+00:00", "2026-2027"),
    ("2026-03-31T18:30:00.000001+00:00", "2026-2027"),
    ("2026-04-01T00:00:00+09:00", "2025-2026"),
    ("2028-02-29T12:00:00+00:00", "2027-2028"),
    ("2027-03-31T18:30:00+00:00", "2027-2028"),
])
def test_period(instant, expected):
    assert financial_year(datetime.fromisoformat(instant)) == expected


def test_century():
    first = datetime(2099, 4, 1, tzinfo=ZoneInfo("Asia/Kolkata"))
    later = first.replace(year=2199)
    assert financial_year(first) == "2099-2100"
    assert financial_year(later) == "2199-2200"
    for issue in (first, later):
        assert format_invoice_number(POLICY, issued_at=issue, counter=1) == "EMT/99-00/0001"


@pytest.mark.parametrize("counter,suffix", [
    (1, "0001"), (42, "0042"), (9999, "9999"), (10000, "10000"), (999999, "999999"),
])
def test_format(counter, suffix):
    assert format_invoice_number(POLICY, issued_at=ISSUE, counter=counter) == "EMT/26-27/" + suffix


@pytest.mark.parametrize("series,maximum", [("A", 99999999), ("EMT", 999999), ("ABCDE", 9999)])
def test_complete_number_limit(series, maximum):
    policy = NumberingPolicy(issuer_scope="a" * 128, series=series)
    assert len(format_invoice_number(policy, issued_at=ISSUE, counter=maximum)) == 16
    with pytest.raises(OverflowError):
        format_invoice_number(policy, issued_at=ISSUE, counter=maximum + 1)


@pytest.mark.parametrize("counter", [True, None, 0, -1, 1.0, "1"])
def test_invalid_counter(counter):
    with pytest.raises(ValueError):
        format_invoice_number(POLICY, issued_at=ISSUE, counter=counter)


def test_explicit_policy_required():
    with pytest.raises(ValueError):
        format_invoice_number(None, issued_at=ISSUE, counter=1)
