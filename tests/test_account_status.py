"""Tests for BIGNEXT-35 account status and suspension."""

from datetime import datetime, timedelta, timezone

import pytest

from app.core.account_status import (
    is_account_access_allowed,
    is_account_suspended,
)
from app.models.user import User


NOW = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)


def make_user(
    *,
    is_active=True,
    suspended_until=None,
):
    return User(
        is_active=is_active,
        suspended_until=suspended_until,
    )


@pytest.mark.parametrize(
    "suspended_until, expected",
    [
        (None, False),
        (NOW + timedelta(days=7), True),
        (NOW - timedelta(days=1), False),
        (NOW, False),
        (NOW + timedelta(microseconds=1), True),
        (NOW - timedelta(microseconds=1), False),
    ],
)
def test_is_account_suspended(suspended_until, expected):
    user = make_user(
        suspended_until=suspended_until,
    )

    assert is_account_suspended(
        user,
        now=NOW,
    ) is expected


@pytest.mark.parametrize(
    "is_active, suspended_until, expected",
    [
        (True, None, True),
        (True, NOW + timedelta(days=7), False),
        (True, NOW - timedelta(days=1), True),
        (True, NOW, True),
        (False, None, False),
        (False, NOW + timedelta(days=7), False),
        (False, NOW - timedelta(days=1), False),
        (False, NOW, False),
    ],
)
def test_is_account_access_allowed(
    is_active,
    suspended_until,
    expected,
):
    user = make_user(
        is_active=is_active,
        suspended_until=suspended_until,
    )

    assert is_account_access_allowed(
        user,
        now=NOW,
    ) is expected


def test_suspension_automatically_expires():
    expiry = NOW + timedelta(hours=1)

    user = make_user(
        suspended_until=expiry,
    )

    assert is_account_access_allowed(
        user,
        now=NOW,
    ) is False

    assert is_account_access_allowed(
        user,
        now=expiry,
    ) is True

    assert user.is_active is True
    assert user.suspended_until == expiry


def test_expired_suspension_does_not_reactivate_account():
    user = make_user(
        is_active=False,
        suspended_until=NOW - timedelta(days=1),
    )

    assert is_account_suspended(
        user,
        now=NOW,
    ) is False

    assert is_account_access_allowed(
        user,
        now=NOW,
    ) is False

    assert user.is_active is False


def test_suspension_uses_current_utc_time():
    user = make_user(
        suspended_until=(
            datetime.now(timezone.utc)
            + timedelta(days=1)
        ),
    )

    assert is_account_suspended(user) is True
    assert is_account_access_allowed(user) is False


def test_expired_suspension_uses_current_utc_time():
    user = make_user(
        suspended_until=(
            datetime.now(timezone.utc)
            - timedelta(days=1)
        ),
    )

    assert is_account_suspended(user) is False
    assert is_account_access_allowed(user) is True


def test_suspension_supports_timezone_offsets():
    expiry = NOW.astimezone(
        timezone(timedelta(hours=5, minutes=30))
    )

    user = make_user(
        suspended_until=expiry,
    )

    assert is_account_suspended(
        user,
        now=NOW,
    ) is False

    assert is_account_access_allowed(
        user,
        now=NOW,
    ) is True