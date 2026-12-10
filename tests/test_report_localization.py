
"""Localization tests for BIGNEXT-35 reporting APIs."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import reports
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import load_translations, translate
from app.main import app
from app.schemas.user_report import ReportPagination


BASE_URL = "/api/v1/reports"

LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

REQUIRED_KEYS = {
    "reports.created_success",
    "reports.retrieved_success",
    "reports.self_report_not_allowed",
    "reports.reported_user_not_found",
    "reports.call_not_found",
    "reports.invalid_call_participants",
    "reports.invalid_pagination",
    "reports.create_failed",
    "reports.retrieve_failed",
    "reports.rate_limit_exceeded",
    "reports.rate_limit_unavailable",
}

BUSINESS_ERRORS = [
    (422, "reports.self_report_not_allowed"),
    (404, "reports.reported_user_not_found"),
    (404, "reports.call_not_found"),
    (403, "reports.invalid_call_participants"),
]


# --------------------------------------------------
# TEST FIXTURE
# --------------------------------------------------


@pytest.fixture
def context(monkeypatch):
    db = MagicMock()

    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
    )

    report = SimpleNamespace(
        id=uuid4(),
        status="pending",
        created_at=datetime.now(timezone.utc),
    )

    redis_client = AsyncMock()
    redis_client.eval.return_value = [1, 3600]

    create_service = MagicMock(
        return_value=report
    )

    history_service = MagicMock(
        return_value=(
            [],
            ReportPagination(
                page=1,
                limit=20,
                total_count=0,
                total_pages=0,
            ),
        )
    )

    monkeypatch.setitem(
        app.dependency_overrides,
        get_db,
        lambda: db,
    )

    monkeypatch.setitem(
        app.dependency_overrides,
        get_current_user,
        lambda: user,
    )

    monkeypatch.setattr(
        app.state,
        "redis",
        redis_client,
        raising=False,
    )

    monkeypatch.setattr(
        reports,
        "create_report",
        create_service,
    )

    monkeypatch.setattr(
        reports,
        "get_my_reports",
        history_service,
    )

    payload = {
        "reported_user_id": str(uuid4()),
        "reason": "harassment",
        "description": "Test report description",
    }

    client = TestClient(app)

    try:
        yield SimpleNamespace(
            client=client,
            db=db,
            user=user,
            report=report,
            redis=redis_client,
            create_service=create_service,
            history_service=history_service,
            payload=payload,
        )

    finally:
        client.close()


# --------------------------------------------------
# HELPER FUNCTIONS
# --------------------------------------------------


def assert_localized_message(
    actual_message,
    message_key,
    language,
):
    messages = load_translations(language)

    assert message_key in messages

    assert actual_message == messages[message_key]

    assert actual_message == translate(
        message_key,
        language,
    )

    if language != "en":
        assert actual_message != load_translations(
            "en"
        )[message_key]


def submit_report(context, language=None):
    headers = {}

    if language is not None:
        headers["Accept-Language"] = language

    return context.client.post(
        BASE_URL,
        json=context.payload,
        headers=headers,
    )


def retrieve_reports(context, language=None):
    headers = {}

    if language is not None:
        headers["Accept-Language"] = language

    return context.client.get(
        f"{BASE_URL}/my",
        headers=headers,
    )


# --------------------------------------------------
# LOCALIZED SUCCESS RESPONSES
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_report_creation_success_localized(
    context,
    language,
):
    response = submit_report(context, language)

    assert response.status_code == 201

    body = response.json()

    assert body["success"] is True

    assert_localized_message(
        body["message"],
        "reports.created_success",
        language,
    )

    assert body["data"]["status"] == "pending"

    assert body["data"]["id"] == str(
        context.report.id
    )

    context.db.commit.assert_called_once()
    context.db.rollback.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_report_history_success_localized(
    context,
    language,
):
    response = retrieve_reports(context, language)

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True

    assert_localized_message(
        body["message"],
        "reports.retrieved_success",
        language,
    )

    assert body["data"] == []

    assert body["pagination"] == {
        "page": 1,
        "limit": 20,
        "total_count": 0,
        "total_pages": 0,
    }

    context.redis.eval.assert_not_awaited()


# --------------------------------------------------
# LOCALIZED BUSINESS VALIDATION ERRORS
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "status_code,message_key",
    BUSINESS_ERRORS,
)
def test_report_business_errors_localized(
    context,
    language,
    status_code,
    message_key,
):
    context.create_service.side_effect = (
        LocalizedHTTPException(
            status_code=status_code,
            message_key=message_key,
        )
    )

    response = submit_report(context, language)

    assert response.status_code == status_code

    assert_localized_message(
        response.json()["detail"],
        message_key,
        language,
    )

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# LOCALIZED DATABASE ERRORS
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_report_creation_failure_localized(
    context,
    language,
):
    context.create_service.side_effect = (
        SQLAlchemyError("Simulated database failure")
    )

    response = submit_report(context, language)

    assert response.status_code == 503

    assert_localized_message(
        response.json()["detail"],
        "reports.create_failed",
        language,
    )

    assert (
        "Simulated database failure"
        not in response.text
    )

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_report_history_failure_localized(
    context,
    language,
):
    context.history_service.side_effect = (
        SQLAlchemyError("Simulated database failure")
    )

    response = retrieve_reports(context, language)

    assert response.status_code == 503

    assert_localized_message(
        response.json()["detail"],
        "reports.retrieve_failed",
        language,
    )

    assert (
        "Simulated database failure"
        not in response.text
    )

    context.db.rollback.assert_called_once()


@pytest.mark.parametrize("language", LANGUAGES)
def test_report_invalid_pagination_localized(
    context,
    language,
):
    context.history_service.side_effect = (
        LocalizedHTTPException(
            status_code=422,
            message_key="reports.invalid_pagination",
        )
    )

    response = retrieve_reports(context, language)

    assert response.status_code == 422

    assert_localized_message(
        response.json()["detail"],
        "reports.invalid_pagination",
        language,
    )

    context.db.rollback.assert_called_once()


# --------------------------------------------------
# LOCALIZED RATE LIMIT ERRORS
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_rate_limit_exceeded_localized(
    context,
    language,
):
    context.redis.eval.return_value = [0, 1800]

    response = submit_report(context, language)

    assert response.status_code == 429

    assert_localized_message(
        response.json()["detail"],
        "reports.rate_limit_exceeded",
        language,
    )

    assert response.headers["Retry-After"] == "1800"

    context.create_service.assert_not_called()
    context.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_rate_limit_unavailable_localized(
    context,
    language,
):
    context.redis.eval.side_effect = RedisError(
        "Simulated Redis failure"
    )

    response = submit_report(context, language)

    assert response.status_code == 503

    assert_localized_message(
        response.json()["detail"],
        "reports.rate_limit_unavailable",
        language,
    )

    assert "Simulated Redis failure" not in response.text

    context.create_service.assert_not_called()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# LANGUAGE SELECTION AND FALLBACK
# --------------------------------------------------


@pytest.mark.parametrize(
    "language,expected_language",
    [
        (None, "en"),
        ("fr", "en"),
        ("de", "en"),
        ("ml-IN", "ml"),
        ("hi-IN", "hi"),
        ("kn-IN", "kn"),
        ("ta-IN", "ta"),
        ("te-IN", "te"),
        ("fr,ml;q=0.9,en;q=0.5", "ml"),
    ],
)
def test_report_language_selection(
    context,
    language,
    expected_language,
):
    response = submit_report(context, language)

    assert response.status_code == 201

    assert_localized_message(
        response.json()["message"],
        "reports.created_success",
        expected_language,
    )


@pytest.mark.parametrize(
    "language,expected_language",
    [
        (None, "en"),
        ("fr", "en"),
        ("ml-IN", "ml"),
        ("hi-IN", "hi"),
        ("fr,ta;q=0.9,en;q=0.5", "ta"),
    ],
)
def test_report_error_language_selection(
    context,
    language,
    expected_language,
):
    context.redis.eval.return_value = [0, 1800]

    response = submit_report(context, language)

    assert response.status_code == 429

    assert_localized_message(
        response.json()["detail"],
        "reports.rate_limit_exceeded",
        expected_language,
    )

    assert response.headers["Retry-After"] == "1800"


# --------------------------------------------------
# TRANSLATION KEY COMPLETENESS
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_required_report_translations_exist(language):
    messages = load_translations(language)

    assert REQUIRED_KEYS.issubset(messages.keys())

    for key in REQUIRED_KEYS:
        message = messages[key]

        assert isinstance(message, str)
        assert message.strip()
        assert message != key
        assert "\ufffd" not in message
        assert "??" not in message

        if language != "en":
            assert message != load_translations(
                "en"
            )[key]


# --------------------------------------------------
# TRANSLATION UNICODE INTEGRITY
# --------------------------------------------------


@pytest.mark.parametrize(
    "language,script_start,script_end",
    [
        ("ml", 0x0D00, 0x0D7F),
        ("hi", 0x0900, 0x097F),
        ("kn", 0x0C80, 0x0CFF),
        ("ta", 0x0B80, 0x0BFF),
        ("te", 0x0C00, 0x0C7F),
    ],
)
def test_report_translation_unicode_integrity(
    language,
    script_start,
    script_end,
):
    messages = load_translations(language)

    for key in REQUIRED_KEYS:
        message = messages[key]

        assert isinstance(message, str)
        assert message.strip()
        assert not message.isascii()
        assert "\ufffd" not in message
        assert "??" not in message

        assert any(
            script_start <= ord(character) <= script_end
            for character in message
        ), (
            f"{language}: {key} is missing "
            "expected script characters"
        )
