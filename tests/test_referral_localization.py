
"""BIGNEXT-52: Multilingual referral API tests."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.main import app
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.localization import load_translations, translate
from app.api.routes import referrals

from app.services.referral_service import (
    InvalidReferralCodeError,
    ReferralUserNotFoundError,
    ReferralUserInactiveError,
    ReferralCodeGenerationError,
)


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

BASE_URL = "/api/v1/referrals"

VALID_CODE = "TB8K4M2XP"


@pytest.fixture
def referral_environment(monkeypatch):
    """Mock referral services and authentication."""

    db = MagicMock()

    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
    )

    code = SimpleNamespace(
        referral_code=VALID_CODE,
        is_active=True,
        created_at=datetime.now(timezone.utc),
    )

    stats = {
        "total_referrals": 5,
        "successful_referrals": 2,
        "total_coins_earned": 100,
    }

    history = {
        "items": [],
        "total": 0,
        "page": 1,
        "limit": 20,
    }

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

    code_service = MagicMock(return_value=code)
    stats_service = MagicMock(return_value=stats)
    history_service = MagicMock(return_value=history)
    validate_service = MagicMock(return_value=code)

    monkeypatch.setattr(
        referrals,
        "get_or_create_referral_code",
        code_service,
    )

    monkeypatch.setattr(
        referrals,
        "get_referral_stats",
        stats_service,
    )

    monkeypatch.setattr(
        referrals,
        "get_referral_history",
        history_service,
    )

    monkeypatch.setattr(
        referrals,
        "validate_referral_code",
        validate_service,
    )

    client = TestClient(app)

    try:
        yield SimpleNamespace(
            client=client,
            db=db,
            user=user,
            code=code,
            stats=stats,
            history=history,
            code_service=code_service,
            stats_service=stats_service,
            history_service=history_service,
            validate_service=validate_service,
        )
    finally:
        client.close()


def assert_localized_message(
    actual_message,
    message_key,
    language,
):
    """Verify translation availability and accuracy."""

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


# --------------------------------------------------
# Localized success responses
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_referral_code_success_localized(
    referral_environment,
    language,
):
    env = referral_environment

    response = env.client.get(
        f"{BASE_URL}/me",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True

    assert_localized_message(
        body["message"],
        "referral.code_retrieved_success",
        language,
    )

    assert body["data"]["referral_code"] == VALID_CODE
    assert body["data"]["is_active"] is True

    env.db.commit.assert_called_once()


@pytest.mark.parametrize("language", LANGUAGES)
def test_referral_stats_success_localized(
    referral_environment,
    language,
):
    env = referral_environment

    response = env.client.get(
        f"{BASE_URL}/me/stats",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True
    assert body["data"] == env.stats

    assert_localized_message(
        body["message"],
        "referral.stats_retrieved_success",
        language,
    )

    env.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_referral_history_success_localized(
    referral_environment,
    language,
):
    env = referral_environment

    response = env.client.get(
        f"{BASE_URL}/history",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True
    assert body["data"] == env.history

    assert_localized_message(
        body["message"],
        "referral.history_retrieved_success",
        language,
    )

    env.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_valid_referral_code_localized(
    referral_environment,
    language,
):
    env = referral_environment

    response = env.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": VALID_CODE},
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True
    assert body["data"]["is_valid"] is True

    assert_localized_message(
        body["message"],
        "referral.code_valid",
        language,
    )

    env.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_invalid_referral_code_localized(
    referral_environment,
    language,
):
    env = referral_environment

    env.validate_service.side_effect = (
        InvalidReferralCodeError("Invalid referral code")
    )

    response = env.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": VALID_CODE},
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True
    assert body["data"]["is_valid"] is False

    assert_localized_message(
        body["message"],
        "referral.code_invalid",
        language,
    )

    env.db.commit.assert_not_called()


# --------------------------------------------------
# Localized error responses
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "error_class, status_code, message_key",
    [
        (
            ReferralUserNotFoundError,
            404,
            "referral.user_not_found",
        ),
        (
            ReferralUserInactiveError,
            403,
            "referral.user_inactive",
        ),
        (
            ReferralCodeGenerationError,
            503,
            "referral.code_retrieve_failed",
        ),
        (
            SQLAlchemyError,
            503,
            "referral.code_retrieve_failed",
        ),
    ],
)
def test_referral_code_errors_localized(
    referral_environment,
    language,
    error_class,
    status_code,
    message_key,
):
    env = referral_environment

    env.code_service.side_effect = error_class(
        "Simulated referral error"
    )

    response = env.client.get(
        f"{BASE_URL}/me",
        headers={"Accept-Language": language},
    )

    assert response.status_code == status_code

    assert_localized_message(
        response.json()["detail"],
        message_key,
        language,
    )

    env.db.rollback.assert_called_once()
    env.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_referral_stats_error_localized(
    referral_environment,
    language,
):
    env = referral_environment

    env.stats_service.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    response = env.client.get(
        f"{BASE_URL}/me/stats",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 503

    assert_localized_message(
        response.json()["detail"],
        "referral.stats_retrieve_failed",
        language,
    )

    env.db.rollback.assert_called_once()
    env.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_referral_history_error_localized(
    referral_environment,
    language,
):
    env = referral_environment

    env.history_service.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    response = env.client.get(
        f"{BASE_URL}/history",
        headers={"Accept-Language": language},
    )

    assert response.status_code == 503

    assert_localized_message(
        response.json()["detail"],
        "referral.history_retrieve_failed",
        language,
    )

    env.db.rollback.assert_called_once()
    env.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_referral_validation_error_localized(
    referral_environment,
    language,
):
    env = referral_environment

    env.validate_service.side_effect = SQLAlchemyError(
        "Database unavailable"
    )

    response = env.client.post(
        f"{BASE_URL}/validate",
        json={"referral_code": VALID_CODE},
        headers={"Accept-Language": language},
    )

    assert response.status_code == 503

    assert_localized_message(
        response.json()["detail"],
        "referral.validation_failed",
        language,
    )

    env.db.rollback.assert_called_once()
    env.db.commit.assert_not_called()


# --------------------------------------------------
# Default language and fallback
# --------------------------------------------------


def test_referral_default_language(
    referral_environment,
):
    env = referral_environment

    response = env.client.get(
        f"{BASE_URL}/me",
    )

    assert response.status_code == 200

    assert_localized_message(
        response.json()["message"],
        "referral.code_retrieved_success",
        "en",
    )


def test_unsupported_language_falls_back_to_english(
    referral_environment,
):
    env = referral_environment

    response = env.client.get(
        f"{BASE_URL}/me",
        headers={"Accept-Language": "fr"},
    )

    assert response.status_code == 200

    assert_localized_message(
        response.json()["message"],
        "referral.code_retrieved_success",
        "en",
    )
# --------------------------------------------------
# BIGNEXT-52: REFERRAL TRANSLATION UNICODE INTEGRITY
# --------------------------------------------------

@pytest.mark.parametrize(
    "language, script_start, script_end",
    [
        ("ml", 0x0D00, 0x0D7F),
        ("hi", 0x0900, 0x097F),
        ("kn", 0x0C80, 0x0CFF),
        ("ta", 0x0B80, 0x0BFF),
        ("te", 0x0C00, 0x0C7F),
    ],
)
def test_referral_translation_unicode_integrity(
    language,
    script_start,
    script_end,
):
    translations = load_translations(language)

    referral_messages = {
        key: value
        for key, value in translations.items()
        if key.startswith("referral.")
    }

    assert len(referral_messages) >= 15

    for key, message in referral_messages.items():
        assert isinstance(message, str)
        assert message.strip(), f"{language}: {key} is empty"

        assert not message.isascii(), (
            f"{language}: {key} contains only ASCII characters"
        )

        assert "\ufffd" not in message, (
            f"{language}: {key} contains replacement characters"
        )

        assert "??" not in message, (
            f"{language}: {key} contains corrupted characters"
        )

        assert any(
            script_start <= ord(character) <= script_end
            for character in message
        ), (
            f"{language}: {key} is missing expected script characters"
        )