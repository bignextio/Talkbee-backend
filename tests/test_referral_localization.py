"""BIGNEXT-57: Localized referral errors and transaction handling."""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from app.api.routes import referrals
from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.localization import load_translations, translate
from app.main import app
from app.services import referral_service


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

BASE_URL = "/referrals"

VALID_CODE = "A1B2C3D4E5"

STORAGE_KEY = "referral.storage_unavailable"

CLAIM_ERRORS = [
    (
        "missing_user",
        403,
        "referral.claim_active_account_required",
    ),
    (
        "inactive_user",
        403,
        "referral.claim_active_account_required",
    ),
    (
        "duplicate",
        409,
        "referral.claim_already_claimed",
    ),
    (
        "existing",
        403,
        "referral.claim_window_expired",
    ),
    (
        "expired",
        403,
        "referral.claim_window_expired",
    ),
    (
        "invalid_code",
        404,
        "referral.claim_invalid_code",
    ),
    (
        "self_referral",
        422,
        "referral.claim_self_referral",
    ),
    (
        "paid_call",
        403,
        "referral.claim_after_paid_call",
    ),
]

STORAGE_ENDPOINTS = [
    ("GET", "/me"),
    ("GET", "/me/stats"),
    ("GET", "/history"),
    ("POST", "/validate"),
    ("POST", "/claim"),
]

REQUIRED_KEYS = {
    STORAGE_KEY,
    "referral.claim_active_account_required",
    "referral.claim_already_claimed",
    "referral.claim_window_expired",
    "referral.claim_invalid_code",
    "referral.claim_self_referral",
    "referral.claim_after_paid_call",
    "referral.claim_existing_account",
}


# --------------------------------------------------
# TEST FIXTURE
# --------------------------------------------------


@pytest.fixture
def referral_environment(monkeypatch):
    db = MagicMock()

    user = SimpleNamespace(
        is_deletion_requested=False,
        deleted_at=None,
        id=uuid4(),
        is_active=True,
        referral_claim_expires_at=(
            datetime.now(timezone.utc)
            + timedelta(hours=1)
        ),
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

    # Program settings come from the DB; keep the scripted scalar sequence.
    monkeypatch.setattr(
        referral_service,
        "get_program_settings",
        lambda *args, **kwargs: SimpleNamespace(
            enabled=True,
            campaign_start_at=None,
            campaign_end_at=None,
            minimum_account_age_days=0,
            max_referrals_per_user=None,
            max_attributions_per_ip_per_day=5,
            max_referrals_per_referrer_per_day=10,
        ),
    )
    monkeypatch.setattr(referral_service, "_fraud_flags", lambda *args, **kwargs: [])

    client = TestClient(app)

    try:
        yield SimpleNamespace(
            client=client,
            db=db,
            user=user,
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


def send_request(
    env,
    method,
    endpoint,
    language=None,
):
    headers = {}

    if language is not None:
        headers["Accept-Language"] = language

    kwargs = {"headers": headers}

    if method == "POST":
        kwargs["json"] = {
            "referral_code": VALID_CODE,
        }

    return env.client.request(
        method,
        f"{BASE_URL}{endpoint}",
        **kwargs,
    )


def simulate_database_failure(
    env,
    monkeypatch,
    endpoint,
):
    error = SQLAlchemyError(
        "Simulated database failure"
    )

    if endpoint == "/me":
        monkeypatch.setattr(
            referrals,
            "get_user_code",
            MagicMock(side_effect=error),
        )

    elif endpoint == "/validate":
        monkeypatch.setattr(
            referrals,
            "active_code",
            MagicMock(side_effect=error),
        )

    elif endpoint == "/claim":
        monkeypatch.setattr(
            referrals,
            "claim_referral",
            MagicMock(side_effect=error),
        )

    else:
        env.db.scalar.side_effect = error


# --------------------------------------------------
# LOCALIZED DATABASE ERRORS
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "method, endpoint",
    STORAGE_ENDPOINTS,
)
def test_referral_storage_errors_localized(
    referral_environment,
    monkeypatch,
    language,
    method,
    endpoint,
):
    env = referral_environment

    simulate_database_failure(
        env,
        monkeypatch,
        endpoint,
    )

    response = send_request(
        env,
        method,
        endpoint,
        language,
    )

    assert response.status_code == 503

    assert_localized_message(
        response.json()["detail"],
        STORAGE_KEY,
        language,
    )

    assert "Simulated database failure" not in response.text

    env.db.rollback.assert_called_once()
    env.db.commit.assert_not_called()


# --------------------------------------------------
# LOCALIZED REFERRAL CLAIM BUSINESS ERRORS
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "scenario, status_code, message_key",
    CLAIM_ERRORS,
)
def test_referral_claim_errors_localized(
    referral_environment,
    language,
    scenario,
    status_code,
    message_key,
):
    env = referral_environment

    user = env.user

    owner = SimpleNamespace(
        is_deletion_requested=False,
        deleted_at=None,
        user_id=uuid4(),
        referral_code=VALID_CODE,
        is_active=True,
    )

    owner_user = SimpleNamespace(
        id=owner.user_id,
        is_active=True,
        is_deletion_requested=False,
        deleted_at=None,
    )

    if scenario == "missing_user":
        env.db.scalar.side_effect = [
            None,
            None,
        ]

    elif scenario == "inactive_user":
        user.is_active = False

        env.db.scalar.side_effect = [
            None,
            user,
        ]

    elif scenario == "duplicate":
        env.db.scalar.side_effect = [
            None,
            user,
            uuid4(),
        ]

    elif scenario == "existing":
        user.referral_claim_expires_at = None

        env.db.scalar.side_effect = [
            None,
            user,
            None,
        ]

    elif scenario == "expired":
        user.referral_claim_expires_at = (
            datetime.now(timezone.utc)
            - timedelta(hours=1)
        )

        env.db.scalar.side_effect = [
            None,
            user,
            None,
        ]

    elif scenario == "invalid_code":
        env.db.scalar.side_effect = [
            None,
            user,
            None,
            None,
        ]

    elif scenario == "self_referral":
        owner.user_id = user.id

        env.db.scalar.side_effect = [
            user.id,
            user,
            None,
            owner,
        ]

    elif scenario == "paid_call":
        participants = sorted(
            [user, owner_user],
            key=lambda participant: str(participant.id),
        )

        env.db.scalar.side_effect = [
            owner.user_id,
            *participants,
            None,
            owner,
            uuid4(),
        ]

    response = send_request(
        env,
        "POST",
        "/claim",
        language,
    )

    assert response.status_code == status_code

    assert_localized_message(
        response.json()["detail"],
        message_key,
        language,
    )

    env.db.rollback.assert_called_once()
    env.db.commit.assert_not_called()
    env.db.add.assert_not_called()
    env.db.flush.assert_not_called()


# --------------------------------------------------
# DEFAULT LANGUAGE AND LANGUAGE FALLBACK
# --------------------------------------------------


@pytest.mark.parametrize(
    "language, expected_language",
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
def test_referral_language_selection(
    referral_environment,
    monkeypatch,
    language,
    expected_language,
):
    env = referral_environment

    simulate_database_failure(
        env,
        monkeypatch,
        "/me",
    )

    response = send_request(
        env,
        "GET",
        "/me",
        language,
    )

    assert response.status_code == 503

    assert_localized_message(
        response.json()["detail"],
        STORAGE_KEY,
        expected_language,
    )

    env.db.rollback.assert_called_once()
    env.db.commit.assert_not_called()


# --------------------------------------------------
# TRANSLATION KEY COMPLETENESS
# --------------------------------------------------


@pytest.mark.parametrize("language", LANGUAGES)
def test_required_referral_translations_exist(
    language,
):
    translations = load_translations(language)

    assert REQUIRED_KEYS.issubset(
        translations.keys()
    )

    for key in REQUIRED_KEYS:
        message = translations[key]

        assert isinstance(message, str)
        assert message.strip()
        assert message != key
        assert "\ufffd" not in message
        assert "??" not in message


# --------------------------------------------------
# TRANSLATION UNICODE INTEGRITY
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

    for key in REQUIRED_KEYS:
        assert key in translations

        message = translations[key]

        assert isinstance(message, str)
        assert message.strip()

        assert not message.isascii(), (
            f"{language}: {key} contains only ASCII"
        )

        assert "\ufffd" not in message, (
            f"{language}: {key} contains corrupted text"
        )

        assert "??" not in message, (
            f"{language}: {key} contains corrupted text"
        )

        assert any(
            script_start <= ord(character) <= script_end
            for character in message
        ), (
            f"{language}: {key} is missing "
            "expected script characters"
        )