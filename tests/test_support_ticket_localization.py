"""Tests for multilingual support ticket API responses."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.core.database import get_db
from app.core.dependencies import get_authenticated_user
from app.core.localization import load_translations, translate
from app.main import app


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

SUPPORT_URL = "/api/v1/support/tickets"

TICKET_MESSAGE = "I cannot join an audio call."

TICKET_PAYLOAD = {
    "subject": "call",
    "message": TICKET_MESSAGE,
}


@pytest.fixture
def support_environment():
    """Mock database operations and authenticated user."""

    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
    )

    now = datetime.now(timezone.utc)

    ticket = SimpleNamespace(
        id=uuid4(),
        user_id=user.id,
        subject="call",
        message=TICKET_MESSAGE,
        status="open",
        created_at=now,
        updated_at=now,
    )

    db = MagicMock()

    count_query = MagicMock()

    count_query.filter.return_value.scalar.return_value = 1

    list_query = MagicMock()

    (
        list_query.filter.return_value
        .order_by.return_value
        .offset.return_value
        .limit.return_value
        .all.return_value
    ) = [ticket]

    db.query.side_effect = [
        count_query,
        list_query,
    ]

    def refresh_ticket(created_ticket):
        created_ticket.id = ticket.id
        created_ticket.status = ticket.status
        created_ticket.created_at = ticket.created_at
        created_ticket.updated_at = ticket.updated_at

    db.refresh.side_effect = refresh_ticket

    environment = SimpleNamespace(
        user=user,
        ticket=ticket,
        db=db,
        count_query=count_query,
        list_query=list_query,
    )

    original_overrides = app.dependency_overrides.copy()

    app.dependency_overrides[get_db] = lambda: db

    app.dependency_overrides[get_authenticated_user] = (
        lambda: environment.user
    )

    client = TestClient(app)

    environment.client = client

    try:
        yield environment

    finally:
        client.close()

        app.dependency_overrides.clear()

        app.dependency_overrides.update(
            original_overrides
        )


def assert_localized_message(
    actual_message,
    message_key,
    language,
):
    """Verify the translation exists and matches the response."""

    translations = load_translations(language)

    assert message_key in translations

    assert actual_message == translations[message_key]

    assert actual_message == translate(
        message_key,
        language,
    )

    if language != "en":
        assert actual_message != load_translations("en")[
            message_key
        ]


@pytest.mark.parametrize("language", LANGUAGES)
def test_list_support_tickets_success(
    support_environment,
    language,
):
    env = support_environment

    response = env.client.get(
        SUPPORT_URL,
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True

    assert_localized_message(
        body["message"],
        "support.retrieved_success",
        language,
    )

    assert len(body["data"]) == 1

    ticket = body["data"][0]

    assert ticket["id"] == str(env.ticket.id)

    assert ticket["subject"] == "call"

    assert ticket["message"] == TICKET_MESSAGE

    assert ticket["status"] == "open"

    assert body["pagination"] == {
        "page": 1,
        "limit": 20,
        "total_count": 1,
        "total_pages": 1,
    }

    assert env.db.query.call_count == 2

    env.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_create_support_ticket_success(
    support_environment,
    language,
):
    env = support_environment

    response = env.client.post(
        SUPPORT_URL,
        json=TICKET_PAYLOAD,
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 201

    body = response.json()

    assert body["success"] is True

    assert_localized_message(
        body["message"],
        "support.created_success",
        language,
    )

    ticket = body["data"]

    assert ticket["id"] == str(env.ticket.id)

    assert ticket["user_id"] == str(env.user.id)

    assert ticket["subject"] == "call"

    assert ticket["message"] == TICKET_MESSAGE

    assert ticket["status"] == "open"

    env.db.add.assert_called_once()

    env.db.commit.assert_called_once()

    env.db.refresh.assert_called_once()

    env.db.rollback.assert_not_called()

    created_ticket = env.db.add.call_args.args[0]

    assert created_ticket.user_id == env.user.id

    assert created_ticket.message == TICKET_MESSAGE


@pytest.mark.parametrize("language", LANGUAGES)
def test_list_support_tickets_user_not_found(
    support_environment,
    language,
):
    env = support_environment

    env.user = None

    response = env.client.get(
        SUPPORT_URL,
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 404

    assert_localized_message(
        response.json()["detail"],
        "common.user_not_found",
        language,
    )

    env.db.query.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_create_support_ticket_user_not_found(
    support_environment,
    language,
):
    env = support_environment

    env.user = None

    response = env.client.post(
        SUPPORT_URL,
        json=TICKET_PAYLOAD,
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 404

    assert_localized_message(
        response.json()["detail"],
        "common.user_not_found",
        language,
    )

    env.db.add.assert_not_called()

    env.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_list_support_tickets_inactive_account(
    support_environment,
    language,
):
    env = support_environment

    env.user.is_active = False

    response = env.client.get(
        SUPPORT_URL,
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 403

    assert_localized_message(
        response.json()["detail"],
        "auth.account_inactive",
        language,
    )

    env.db.query.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_create_support_ticket_inactive_account(
    support_environment,
    language,
):
    env = support_environment

    env.user.is_active = False

    response = env.client.post(
        SUPPORT_URL,
        json=TICKET_PAYLOAD,
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 403

    assert_localized_message(
        response.json()["detail"],
        "auth.account_inactive",
        language,
    )

    env.db.add.assert_not_called()

    env.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_list_support_tickets_database_failure(
    support_environment,
    language,
):
    env = support_environment

    env.db.query.side_effect = SQLAlchemyError(
        "Internal database error"
    )

    response = env.client.get(
        SUPPORT_URL,
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 500

    assert_localized_message(
        response.json()["detail"],
        "support.retrieve_failed",
        language,
    )

    assert "Internal database error" not in response.text


@pytest.mark.parametrize("language", LANGUAGES)
def test_create_support_ticket_database_failure(
    support_environment,
    language,
):
    env = support_environment

    env.db.commit.side_effect = SQLAlchemyError(
        "Internal database error"
    )

    response = env.client.post(
        SUPPORT_URL,
        json=TICKET_PAYLOAD,
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == 500

    assert_localized_message(
        response.json()["detail"],
        "support.create_failed",
        language,
    )

    assert "Internal database error" not in response.text

    env.db.add.assert_called_once()

    env.db.commit.assert_called_once()

    env.db.rollback.assert_called_once()

    env.db.refresh.assert_not_called()