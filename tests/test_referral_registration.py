
"""BIGNEXT-52: Referral registration API tests."""

from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.core.database import get_db
from app.core.localization import load_translations, translate
from app.api.routes import auth

from app.services.referral_service import (
    InvalidReferralCodeError,
    SelfReferralError,
    ReferralAlreadyClaimedError,
    ReferralEligibilityError,
    ReferralCodeGenerationError,
)


GOOGLE_URL = "/api/v1/auth/google"
VALID_CODE = "TB8K4M2XP"


@pytest.fixture
def context(monkeypatch):
    db = Mock()

    user = SimpleNamespace(
        id=uuid4(),
        google_id="test-google-subject",
        email="referral-user@example.test",
        name="Referral Test User",
        profile_picture=None,
        is_active=True,
    )

    monkeypatch.setitem(
        app.dependency_overrides,
        get_db,
        lambda: db,
    )

    verifier = Mock(
        return_value={
            "google_id": user.google_id,
            "email": user.email,
            "name": user.name,
            "profile_picture": None,
        }
    )

    user_service = Mock(return_value=(user, True))
    claim_service = Mock()
    code_service = Mock()

    access_service = Mock(
        return_value="mock-access-token"
    )

    refresh_service = Mock(
        return_value="mock-refresh-token"
    )

    monkeypatch.setattr(
        auth,
        "verify_google_token",
        verifier,
    )

    monkeypatch.setattr(
        auth,
        "get_or_create_google_user",
        user_service,
    )

    monkeypatch.setattr(
        auth,
        "claim_referral",
        claim_service,
    )

    monkeypatch.setattr(
        auth,
        "get_or_create_referral_code",
        code_service,
    )

    monkeypatch.setattr(
        auth,
        "create_access_token",
        access_service,
    )

    monkeypatch.setattr(
        auth,
        "register_refresh_token",
        refresh_service,
    )

    client = TestClient(app)

    try:
        yield SimpleNamespace(
            client=client,
            db=db,
            user=user,
            verifier=verifier,
            user_service=user_service,
            claim_service=claim_service,
            code_service=code_service,
            access_service=access_service,
            refresh_service=refresh_service,
        )
    finally:
        client.close()


def register(context, **extra_fields):
    payload = {
        "id_token": "mock-google-token",
        **extra_fields,
    }

    return context.client.post(
        GOOGLE_URL,
        json=payload,
        headers={"Accept-Language": "en"},
    )


def assert_successful_registration(context, response):
    assert response.status_code == 201

    body = response.json()

    assert body["success"] is True
    assert body["is_new_user"] is True
    assert body["user"]["id"] == str(context.user.id)

    assert body["tokens"]["access_token"] == (
        "mock-access-token"
    )

    assert body["tokens"]["refresh_token"] == (
        "mock-refresh-token"
    )

    context.db.commit.assert_called_once()
    context.db.rollback.assert_not_called()

    context.code_service.assert_called_once_with(
        context.db,
        context.user.id,
    )


def assert_registration_rejected(
    context,
    response,
    expected_status,
):
    assert response.status_code == expected_status

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()

    context.code_service.assert_not_called()
    context.access_service.assert_not_called()
    context.refresh_service.assert_not_called()


# --------------------------------------------------
# Successful registration
# --------------------------------------------------


def test_registration_without_referral_code(context):
    response = register(context)

    assert_successful_registration(context, response)

    context.claim_service.assert_not_called()


def test_registration_with_valid_referral_code(context):
    response = register(
        context,
        referral_code=VALID_CODE,
    )

    assert_successful_registration(context, response)

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
        is_new_user=True,
    )


@pytest.mark.parametrize(
    "referral_code",
    [
        "tb8k4m2xp",
        " TB8K4M2XP ",
        " tb8k4m2xp ",
    ],
)
def test_registration_normalizes_referral_code(
    context,
    referral_code,
):
    response = register(
        context,
        referral_code=referral_code,
    )

    assert_successful_registration(context, response)

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
        is_new_user=True,
    )


def test_registration_accepts_null_referral_code(context):
    response = register(
        context,
        referral_code=None,
    )

    assert_successful_registration(context, response)

    context.claim_service.assert_not_called()


# --------------------------------------------------
# Request validation
# --------------------------------------------------


@pytest.mark.parametrize(
    "referral_code",
    [
        "",
        "   ",
        "ABC123",
        "TB123",
        "TBABCDEFGH",
        "TB0000000",
        "TB1111111",
        "TBIIIIIII",
        "TBOOOOOOO",
        "TBABC@123",
        123456789,
    ],
)
def test_registration_rejects_invalid_code_format(
    context,
    referral_code,
):
    response = register(
        context,
        referral_code=referral_code,
    )

    assert response.status_code == 422

    context.verifier.assert_not_called()
    context.user_service.assert_not_called()
    context.claim_service.assert_not_called()
    context.code_service.assert_not_called()
    context.db.commit.assert_not_called()


# --------------------------------------------------
# Referral error handling
# --------------------------------------------------


@pytest.mark.parametrize(
    "error_class, expected_status",
    [
        (InvalidReferralCodeError, 400),
        (SelfReferralError, 400),
        (ReferralAlreadyClaimedError, 409),
        (ReferralEligibilityError, 403),
    ],
)
def test_registration_handles_referral_errors(
    context,
    error_class,
    expected_status,
):
    context.claim_service.side_effect = error_class(
        "Test referral error"
    )

    response = register(
        context,
        referral_code=VALID_CODE,
    )

    assert_registration_rejected(
        context,
        response,
        expected_status,
    )

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
        is_new_user=True,
    )


# --------------------------------------------------
# Existing-user login
# --------------------------------------------------


def test_existing_user_login_without_referral(context):
    context.user_service.return_value = (
        context.user,
        False,
    )

    response = register(context)

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True
    assert body["is_new_user"] is False

    context.claim_service.assert_not_called()
    context.code_service.assert_not_called()

    context.db.commit.assert_called_once()
    context.db.rollback.assert_not_called()


def test_existing_user_cannot_claim_referral(context):
    context.user_service.return_value = (
        context.user,
        False,
    )

    context.claim_service.side_effect = (
        ReferralEligibilityError(
            "Existing user is not eligible."
        )
    )

    response = register(
        context,
        referral_code=VALID_CODE,
    )

    assert_registration_rejected(
        context,
        response,
        403,
    )

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
        is_new_user=False,
    )


# --------------------------------------------------
# Client-side eligibility manipulation
# --------------------------------------------------


def test_client_cannot_override_new_user_eligibility(
    context,
):
    context.user_service.return_value = (
        context.user,
        False,
    )

    context.claim_service.side_effect = (
        ReferralEligibilityError(
            "Existing user is not eligible."
        )
    )

    response = register(
        context,
        referral_code=VALID_CODE,
        is_new_user=True,
    )

    assert_registration_rejected(
        context,
        response,
        403,
    )

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
        is_new_user=False,
    )


def test_client_cannot_override_referred_user_id(
    context,
):
    response = register(
        context,
        referral_code=VALID_CODE,
        referred_user_id=str(uuid4()),
    )

    assert_successful_registration(context, response)

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
        is_new_user=True,
    )


# --------------------------------------------------
# Transaction failure handling
# --------------------------------------------------


def test_referral_code_generation_failure(context):
    context.code_service.side_effect = (
        ReferralCodeGenerationError(
            "Unable to generate referral code."
        )
    )

    response = register(context)

    assert response.status_code == 500

    context.code_service.assert_called_once()
    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()

    context.access_service.assert_not_called()
    context.refresh_service.assert_not_called()


def test_code_generation_failure_after_claim(context):
    context.code_service.side_effect = (
        ReferralCodeGenerationError(
            "Unable to generate referral code."
        )
    )

    response = register(
        context,
        referral_code=VALID_CODE,
    )

    assert response.status_code == 500

    context.claim_service.assert_called_once()
    context.code_service.assert_called_once()

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()

    context.access_service.assert_not_called()
    context.refresh_service.assert_not_called()


def test_refresh_token_failure_rolls_back_registration(
    context,
):
    context.refresh_service.side_effect = RuntimeError(
        "Test refresh token failure."
    )

    response = register(
        context,
        referral_code=VALID_CODE,
    )

    assert response.status_code == 500

    context.claim_service.assert_called_once()
    context.code_service.assert_called_once()

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()


def test_commit_failure_rolls_back_registration(context):
    context.db.commit.side_effect = RuntimeError(
        "Test database commit failure."
    )

    response = register(
        context,
        referral_code=VALID_CODE,
    )

    assert response.status_code == 500

    context.claim_service.assert_called_once()
    context.code_service.assert_called_once()

    context.db.commit.assert_called_once()
    context.db.rollback.assert_called_once()


# --------------------------------------------------
# Registration operation ordering
# --------------------------------------------------


def test_referral_claim_runs_before_token_creation(
    context,
):
    operations = []

    context.claim_service.side_effect = (
        lambda *args, **kwargs:
        operations.append("claim")
    )

    context.code_service.side_effect = (
        lambda *args, **kwargs:
        operations.append("generate_code")
    )

    def create_token(*args, **kwargs):
        operations.append("access_token")
        return "mock-access-token"

    def create_refresh_token(*args, **kwargs):
        operations.append("refresh_token")
        return "mock-refresh-token"

    context.access_service.side_effect = create_token

    context.refresh_service.side_effect = (
        create_refresh_token
    )

    context.db.commit.side_effect = (
        lambda: operations.append("commit")
    )

    response = register(
        context,
        referral_code=VALID_CODE,
    )

    assert_successful_registration(context, response)

    assert operations == [
        "claim",
        "generate_code",
        "access_token",
        "refresh_token",
        "commit",
    ]

# --------------------------------------------------
# BIGNEXT-52: REFERRAL REGISTRATION LOCALIZATION
# --------------------------------------------------

@pytest.mark.parametrize(
    "language",
    ["en", "ml", "hi", "kn", "ta", "te"],
)
@pytest.mark.parametrize(
    "error_class, expected_status, message_key",
    [
        (
            InvalidReferralCodeError,
            400,
            "referral.claim_invalid_code",
        ),
        (
            SelfReferralError,
            400,
            "referral.claim_self_referral",
        ),
        (
            ReferralAlreadyClaimedError,
            409,
            "referral.claim_already_claimed",
        ),
        (
            ReferralEligibilityError,
            403,
            "referral.claim_not_eligible",
        ),
    ],
)
def test_referral_registration_error_localization(
    context,
    language,
    error_class,
    expected_status,
    message_key,
):
    context.claim_service.side_effect = error_class(
        "Mock referral error"
    )

    response = context.client.post(
        GOOGLE_URL,
        json={
            "id_token": "mock-google-token",
            "referral_code": VALID_CODE,
        },
        headers={
            "Accept-Language": language,
        },
    )

    assert response.status_code == expected_status

    translations = load_translations(language)

    assert message_key in translations

    expected_message = translations[message_key]

    assert response.json() == {
        "detail": expected_message,
    }

    assert expected_message == translate(
        message_key,
        language,
    )

    if language != "en":
        assert expected_message != translate(
            message_key,
            "en",
        )

    context.claim_service.assert_called_once_with(
        context.db,
        context.user.id,
        VALID_CODE,
        is_new_user=True,
    )

    context.db.rollback.assert_called_once()
    context.db.commit.assert_not_called()

    context.code_service.assert_not_called()
    context.access_service.assert_not_called()
    context.refresh_service.assert_not_called()
