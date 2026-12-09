"""Unit tests for account warning retrieval."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.exceptions import LocalizedHTTPException
from app.core.localization import translate
from app.models.report_moderation_action import (
    ModerationAction,
    ReportModerationAction,
)
from app.schemas.warning import WarningData
from app.services.warning_service import get_my_warnings


LANGUAGES = ("en", "ml", "hi", "kn", "ta", "te")

MESSAGE_KEY = "notification.moderation_warning"

ENGLISH_MESSAGE = (
    "You have received a warning for violating "
    "Emotalker community guidelines."
)


# ---------------------------------------------------------
# Fixtures
# ---------------------------------------------------------


@pytest.fixture
def db():
    session = MagicMock(spec=Session)

    session.scalar.return_value = 0
    session.execute.return_value.all.return_value = []

    return session


@pytest.fixture
def user_id():
    return uuid4()


def make_warning_record(created_at=None):
    return SimpleNamespace(
        id=uuid4(),
        created_at=(
            created_at or datetime.now(timezone.utc)
        ),
    )


# ---------------------------------------------------------
# Warning retrieval
# ---------------------------------------------------------


def test_get_my_warnings_returns_records(db, user_id):
    record = make_warning_record()

    db.scalar.return_value = 1
    db.execute.return_value.all.return_value = [record]

    warnings, total = get_my_warnings(db, user_id)

    assert total == 1
    assert len(warnings) == 1

    warning = warnings[0]

    assert isinstance(warning, WarningData)
    assert warning.id == record.id
    assert warning.created_at == record.created_at
    assert warning.message == ENGLISH_MESSAGE

    db.scalar.assert_called_once()
    db.execute.assert_called_once()


def test_get_my_warnings_returns_multiple_records(
    db,
    user_id,
):
    now = datetime.now(timezone.utc)

    records = [
        make_warning_record(now),
        make_warning_record(now - timedelta(days=1)),
        make_warning_record(now - timedelta(days=2)),
    ]

    db.scalar.return_value = 3
    db.execute.return_value.all.return_value = records

    warnings, total = get_my_warnings(db, user_id)

    assert total == 3
    assert len(warnings) == 3

    assert [warning.id for warning in warnings] == [
        record.id for record in records
    ]


def test_get_my_warnings_empty_result(db, user_id):
    warnings, total = get_my_warnings(db, user_id)

    assert warnings == []
    assert total == 0


def test_get_my_warnings_null_count(db, user_id):
    db.scalar.return_value = None

    warnings, total = get_my_warnings(db, user_id)

    assert warnings == []
    assert total == 0


# ---------------------------------------------------------
# Account ownership and action filtering
# ---------------------------------------------------------


def test_warning_queries_filter_by_account(db, user_id):
    get_my_warnings(db, user_id)

    count_query = db.scalar.call_args.args[0]
    data_query = db.execute.call_args.args[0]

    expected_filter = (
        ReportModerationAction.reported_user_id == user_id
    )

    for query in (count_query, data_query):
        assert any(
            condition.compare(expected_filter)
            for condition in query.whereclause.clauses
        )

        compiled = query.compile()

        assert user_id in compiled.params.values()


def test_warning_queries_filter_warning_actions_only(
    db,
    user_id,
):
    get_my_warnings(db, user_id)

    count_query = db.scalar.call_args.args[0]
    data_query = db.execute.call_args.args[0]

    expected_filter = (
        ReportModerationAction.action
        == ModerationAction.WARNING.value
    )

    for query in (count_query, data_query):
        assert any(
            condition.compare(expected_filter)
            for condition in query.whereclause.clauses
        )

        compiled = query.compile()

        assert "warning" in compiled.params.values()


# ---------------------------------------------------------
# Privacy and confidential information
# ---------------------------------------------------------


def test_warning_query_selects_only_public_fields(
    db,
    user_id,
):
    get_my_warnings(db, user_id)

    query = db.execute.call_args.args[0]

    selected_fields = {
        column.key
        for column in query.selected_columns
    }

    assert selected_fields == {
        "id",
        "created_at",
    }


def test_warning_response_excludes_confidential_fields(
    db,
    user_id,
):
    record = make_warning_record()

    record.report_id = uuid4()
    record.admin_id = uuid4()
    record.reporter_id = uuid4()
    record.reported_user_id = user_id
    record.reason = "Confidential moderation reason"
    record.admin_notes = "Private investigation notes"
    record.action = "warning"

    db.scalar.return_value = 1
    db.execute.return_value.all.return_value = [record]

    warnings, total = get_my_warnings(db, user_id)

    assert total == 1

    response = warnings[0].model_dump()

    assert response == {
        "id": record.id,
        "message": ENGLISH_MESSAGE,
        "created_at": record.created_at,
    }


# ---------------------------------------------------------
# Sorting
# ---------------------------------------------------------


def test_warnings_ordered_newest_first(db, user_id):
    get_my_warnings(db, user_id)

    query = db.execute.call_args.args[0]

    sql = str(query.compile()).lower()

    order_by = sql.split("order by", 1)[1]

    assert "created_at desc" in order_by
    assert ".id desc" in order_by

    assert (
        order_by.index("created_at desc")
        < order_by.index(".id desc")
    )


# ---------------------------------------------------------
# Pagination
# ---------------------------------------------------------


@pytest.mark.parametrize(
    "page,limit,expected_offset",
    [
        (1, 20, 0),
        (2, 20, 20),
        (3, 10, 20),
        (5, 5, 20),
        (1, 1, 0),
        (2, 100, 100),
    ],
)
def test_warning_pagination(
    db,
    user_id,
    page,
    limit,
    expected_offset,
):
    get_my_warnings(
        db,
        user_id,
        page=page,
        limit=limit,
    )

    query = db.execute.call_args.args[0]

    assert query._offset_clause.value == expected_offset
    assert query._limit_clause.value == limit


def test_warning_default_pagination(db, user_id):
    get_my_warnings(db, user_id)

    query = db.execute.call_args.args[0]

    assert query._offset_clause.value == 0
    assert query._limit_clause.value == 20


def test_warning_total_count_independent_of_page_size(
    db,
    user_id,
):
    db.scalar.return_value = 45

    db.execute.return_value.all.return_value = [
        make_warning_record()
        for _ in range(5)
    ]

    warnings, total = get_my_warnings(
        db,
        user_id,
        page=3,
        limit=20,
    )

    assert total == 45
    assert len(warnings) == 5


def test_warning_page_beyond_available_records(
    db,
    user_id,
):
    db.scalar.return_value = 5

    warnings, total = get_my_warnings(
        db,
        user_id,
        page=10,
        limit=20,
    )

    assert warnings == []
    assert total == 5


@pytest.mark.parametrize(
    "page,limit",
    [
        (0, 20),
        (-1, 20),
        (1, 0),
        (1, -1),
        (1, 101),
        (1, 1000),
    ],
)
def test_invalid_warning_pagination(
    db,
    user_id,
    page,
    limit,
):
    with pytest.raises(LocalizedHTTPException) as error:
        get_my_warnings(
            db,
            user_id,
            page=page,
            limit=limit,
        )

    assert error.value.status_code == 422

    assert error.value.message_key == (
        "reports.invalid_pagination"
    )

    db.scalar.assert_not_called()
    db.execute.assert_not_called()


# ---------------------------------------------------------
# Localization
# ---------------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_warning_message_localization(
    db,
    user_id,
    language,
):
    record = make_warning_record()

    db.scalar.return_value = 1
    db.execute.return_value.all.return_value = [record]

    warnings, total = get_my_warnings(
        db,
        user_id,
        language=language,
    )

    assert total == 1

    expected_message = translate(
        MESSAGE_KEY,
        language,
    )

    assert warnings[0].message == expected_message
    assert warnings[0].message != MESSAGE_KEY

    if language == "en":
        assert warnings[0].message == ENGLISH_MESSAGE

    else:
        assert warnings[0].message != ENGLISH_MESSAGE


def test_default_warning_language_is_english(
    db,
    user_id,
):
    db.scalar.return_value = 1

    db.execute.return_value.all.return_value = [
        make_warning_record()
    ]

    warnings, _ = get_my_warnings(db, user_id)

    assert warnings[0].message == ENGLISH_MESSAGE


# ---------------------------------------------------------
# Database failure handling
# ---------------------------------------------------------


def test_warning_count_database_failure_propagates(
    db,
    user_id,
):
    db.scalar.side_effect = SQLAlchemyError(
        "Warning count failed"
    )

    with pytest.raises(
        SQLAlchemyError,
        match="Warning count failed",
    ):
        get_my_warnings(db, user_id)

    db.execute.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_warning_query_database_failure_propagates(
    db,
    user_id,
):
    db.scalar.return_value = 1

    db.execute.side_effect = SQLAlchemyError(
        "Warning retrieval failed"
    )

    with pytest.raises(
        SQLAlchemyError,
        match="Warning retrieval failed",
    ):
        get_my_warnings(db, user_id)

    db.commit.assert_not_called()
    db.rollback.assert_not_called()


# ---------------------------------------------------------
# Transaction ownership
# ---------------------------------------------------------


def test_warning_retrieval_does_not_modify_database(
    db,
    user_id,
):
    db.scalar.return_value = 1

    db.execute.return_value.all.return_value = [
        make_warning_record()
    ]

    get_my_warnings(db, user_id)

    db.add.assert_not_called()
    db.delete.assert_not_called()
    db.flush.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()
    db.refresh.assert_not_called()
    db.close.assert_not_called()