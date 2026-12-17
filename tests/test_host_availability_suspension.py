"""Host discovery suspension tests for BIGNEXT-35."""

from unittest.mock import MagicMock

import pytest
from sqlalchemy.dialects import postgresql

from app.services.host_availability_service import (
    _CANDIDATE_BATCH_SIZE,
    _fetch_active_host_batch,
)


def build_host_query(
    *,
    audio_enabled=None,
    video_enabled=None,
    sort_by="created_at",
    order="desc",
    offset=0,
):
    """Capture the actual SQLAlchemy host discovery query."""

    db = MagicMock()

    db.scalars.return_value.all.return_value = []

    result = _fetch_active_host_batch(
        db,
        audio_enabled=audio_enabled,
        video_enabled=video_enabled,
        sort_by=sort_by,
        order=order,
        offset=offset,
    )

    assert result == []

    db.scalars.assert_called_once()

    statement = db.scalars.call_args.args[0]

    compiled = statement.compile(
        dialect=postgresql.dialect(),
        compile_kwargs={"literal_binds": True},
    )

    sql = " ".join(str(compiled).lower().split())

    return sql


def test_host_query_joins_user_account():
    sql = build_host_query()

    assert "join users on users.id = hosts.user_id" in sql


def test_host_query_requires_active_host():
    sql = build_host_query()

    assert "hosts.is_active is true" in sql


def test_host_query_requires_active_user():
    sql = build_host_query()

    assert "users.is_active is true" in sql


def test_host_query_checks_suspension_expiry():
    sql = build_host_query()

    assert (
        "(users.suspended_until is null "
        "or users.suspended_until <= now())"
    ) in sql


@pytest.mark.parametrize(
    "audio_enabled",
    [True, False],
)
def test_audio_filter_preserved(audio_enabled):
    sql = build_host_query(
        audio_enabled=audio_enabled,
    )

    expected = str(audio_enabled).lower()

    assert f"hosts.audio_enabled = {expected}" in sql

    assert "users.is_active is true" in sql


@pytest.mark.parametrize(
    "video_enabled",
    [True, False],
)
def test_video_filter_preserved(video_enabled):
    sql = build_host_query(
        video_enabled=video_enabled,
    )

    expected = str(video_enabled).lower()

    assert f"hosts.video_enabled = {expected}" in sql

    assert "users.is_active is true" in sql


def test_optional_media_filters_omitted():
    sql = build_host_query()

    # Extract the main host discovery WHERE clause,
    # excluding rating-related SQL subqueries.
    where_clause = sql.rsplit(
        " where ", 1
    )[1].split(
        " order by ", 1
    )[0]

    assert "hosts.audio_enabled" not in where_clause
    assert "hosts.video_enabled" not in where_clause

    # Confirm that account restrictions remain applied.
    assert "hosts.is_active is true" in where_clause
    assert "users.is_active is true" in where_clause
    assert "users.suspended_until is null" in where_clause
    assert "users.suspended_until <= now()" in where_clause
def test_combined_media_filters_preserved():
    sql = build_host_query(
        audio_enabled=True,
        video_enabled=False,
    )

    assert "hosts.audio_enabled = true" in sql
    assert "hosts.video_enabled = false" in sql
    assert "users.is_active is true" in sql
    assert "users.suspended_until <= now()" in sql


@pytest.mark.parametrize(
    "sort_by,order",
    [
        ("created_at", "asc"),
        ("created_at", "desc"),
        ("display_name", "asc"),
        ("display_name", "desc"),
    ],
)
def test_sorting_preserved(sort_by, order):
    sql = build_host_query(
        sort_by=sort_by,
        order=order,
    )

    assert (
        f"order by hosts.{sort_by} {order}, "
        "hosts.id asc"
    ) in sql


@pytest.mark.parametrize(
    "offset",
    [0, 300, 600],
)
def test_candidate_batch_pagination_preserved(offset):
    sql = build_host_query(offset=offset)

    assert f"limit {_CANDIDATE_BATCH_SIZE}" in sql
    assert f"offset {offset}" in sql


def test_suspension_filter_preserved_with_all_options():
    sql = build_host_query(
        audio_enabled=True,
        video_enabled=True,
        sort_by="display_name",
        order="asc",
        offset=300,
    )

    assert "join users on users.id = hosts.user_id" in sql
    assert "hosts.is_active is true" in sql
    assert "users.is_active is true" in sql

    assert (
        "(users.suspended_until is null "
        "or users.suspended_until <= now())"
    ) in sql

    assert "hosts.audio_enabled = true" in sql
    assert "hosts.video_enabled = true" in sql
    assert "order by hosts.display_name asc, hosts.id asc" in sql
    assert "limit 300" in sql
    assert "offset 300" in sql


def test_host_query_excludes_pending_deletion():
    sql = build_host_query()
    where_clause = sql.split(" where ", 1)[1]
    assert "users.is_deletion_requested is false" in where_clause


def test_host_query_excludes_deleted_accounts():
    sql = build_host_query()
    where_clause = sql.split(" where ", 1)[1]
    assert "users.deleted_at is null" in where_clause


@pytest.mark.parametrize("audio_enabled", [True, False, None])
def test_deletion_filters_preserved_with_media_options(audio_enabled):
    sql = build_host_query(
        audio_enabled=audio_enabled,
        video_enabled=True,
        sort_by="display_name",
        order="asc",
        offset=300,
    )

    where_clause = sql.split(" where ", 1)[1]

    assert "users.is_deletion_requested is false" in where_clause
    assert "users.deleted_at is null" in where_clause
    assert "users.is_active is true" in where_clause
    assert "hosts.is_active is true" in where_clause
    assert "users.suspended_until is null" in where_clause
    assert "users.suspended_until <= now()" in where_clause
