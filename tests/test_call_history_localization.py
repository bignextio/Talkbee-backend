
"""Multilingual tests for call history and call details APIs."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.exceptions import LocalizedHTTPException
from app.core.localization import load_translations, translate
from app.main import app
from app.services import call_history_service


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

CALL_ID = "22222222-2222-4222-8222-222222222222"
PARTICIPANT_ID = "11111111-1111-4111-8111-111111111111"

HISTORY_URL = "/api/v1/calls/history"
DETAILS_URL = f"/api/v1/calls/{CALL_ID}"


CALL_ITEM = {
    "id": CALL_ID,
    "participant": {
        "id": PARTICIPANT_ID,
        "name": "Rahul",
        "profile_image": "https://example.com/profile.jpg",
        "role": "host",
    },
    "call_type": "audio",
    "status": "ended",
    "display_status": "completed",
    "coins_per_minute": 10,
    "duration_seconds": 120,
    "coins_charged": 20,
    "started_at": "2026-11-18T10:00:00Z",
    "connected_at": "2026-11-18T10:00:05Z",
    "ended_at": "2026-11-18T10:02:05Z",
    "created_at": "2026-11-18T10:00:00Z",
    "end_reason": "user_ended",
}


HISTORY_DATA = {
    "items": [CALL_ITEM],
    "pagination": {
        "page": 1,
        "limit": 20,
        "total": 1,
        "total_pages": 1,
        "has_next": False,
        "has_previous": False,
    },
}


DETAILS_DATA = {
    **CALL_ITEM,
    "financial_transactions": [
        {
            "transaction_type": "debit",
            "amount_coins": 10,
            "created_at": "2026-11-18T10:00:05Z",
        },
    ],
}


@pytest.fixture
def history_environment():
    """Override authentication and database dependencies."""

    user = SimpleNamespace(
        id=uuid4(),
        name="Test User",
        is_active=True,
    )

    db = MagicMock()

    original_overrides = app.dependency_overrides.copy()

    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_current_user] = lambda: user

    client = TestClient(app)

    try:
        yield SimpleNamespace(
            client=client,
            db=db,
            user=user,
        )
    finally:
        client.close()
        app.dependency_overrides.clear()
        app.dependency_overrides.update(original_overrides)


def assert_localized_message(
    actual,
    key,
    language,
    **params,
):
    """Verify the exact translation and non-English output."""

    assert key in load_translations(language)

    assert actual == translate(
        key,
        language,
        **params,
    )

    if language != "en":
        assert actual != translate(
            key,
            "en",
            **params,
        )


# =========================================================
# 1. CALL HISTORY SUCCESS RESPONSES
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_call_history_success_all_languages(
    language,
    history_environment,
    monkeypatch,
):
    original_result = {
        "success": True,
        "message": "Call history retrieved successfully",
        "data": deepcopy(HISTORY_DATA),
    }

    original_copy = deepcopy(original_result)

    service = MagicMock(return_value=original_result)

    monkeypatch.setattr(
        call_history_service,
        "get_call_history",
        service,
    )

    response = history_environment.client.get(
        HISTORY_URL,
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True

    assert_localized_message(
        body["message"],
        "call.history_retrieved_success",
        language,
    )

    # Preserve all call data and pagination.
    assert body["data"] == HISTORY_DATA

    # Do not mutate the service response.
    assert original_result == original_copy

    service.assert_called_once_with(
        history_environment.db,
        history_environment.user,
        page=1,
        limit=20,
        status=None,
        call_type=None,
        start_date=None,
        end_date=None,
    )


# =========================================================
# 2. CALL DETAILS SUCCESS RESPONSES
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_call_details_success_all_languages(
    language,
    history_environment,
    monkeypatch,
):
    original_result = {
        "success": True,
        "message": "Call details retrieved successfully",
        "data": deepcopy(DETAILS_DATA),
    }

    original_copy = deepcopy(original_result)

    service = MagicMock(return_value=original_result)

    monkeypatch.setattr(
        call_history_service,
        "get_call_details",
        service,
    )

    response = history_environment.client.get(
        DETAILS_URL,
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True

    assert_localized_message(
        body["message"],
        "call.details_retrieved_success",
        language,
    )

    # Preserve participant and financial information.
    assert body["data"] == DETAILS_DATA

    assert original_result == original_copy

    service.assert_called_once_with(
        history_environment.db,
        history_environment.user,
        UUID(CALL_ID),
    )


# =========================================================
# 3. REAL CALL HISTORY SERVICE SUCCESS
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_real_empty_call_history_all_languages(
    language,
    history_environment,
):
    db = history_environment.db

    db.scalars.return_value.all.return_value = []
    db.scalar.return_value = 0
    db.execute.return_value.all.return_value = []

    response = history_environment.client.get(
        HISTORY_URL,
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200

    body = response.json()

    assert body["success"] is True

    assert_localized_message(
        body["message"],
        "call.history_retrieved_success",
        language,
    )

    assert body["data"] == {
        "items": [],
        "pagination": {
            "page": 1,
            "limit": 20,
            "total": 0,
            "total_pages": 0,
            "has_next": False,
            "has_previous": False,
        },
    }

    db.scalars.assert_called_once()
    db.scalar.assert_called_once()
    db.execute.assert_called_once()
    db.commit.assert_not_called()


# =========================================================
# 4. REAL CALL HISTORY VALIDATION ERRORS
# =========================================================

HISTORY_ERROR_CASES = [
    pytest.param(
        {"status": "unsupported"},
        "call.history_invalid_status",
        {},
        id="unsupported-status",
    ),
    pytest.param(
        {"start_date": "2026-11-18T10:00:00"},
        "call.history_timezone_required",
        {"name": "start_date"},
        id="start-date-missing-timezone",
    ),
    pytest.param(
        {"end_date": "2026-11-18T10:00:00"},
        "call.history_timezone_required",
        {"name": "end_date"},
        id="end-date-missing-timezone",
    ),
    pytest.param(
        {
            "start_date": "2026-11-19T10:00:00Z",
            "end_date": "2026-11-18T10:00:00Z",
        },
        "call.history_invalid_date_range",
        {},
        id="invalid-date-range",
    ),
]


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "query_params, key, message_params",
    HISTORY_ERROR_CASES,
)
def test_real_history_errors_all_languages(
    language,
    query_params,
    key,
    message_params,
    history_environment,
):
    response = history_environment.client.get(
        HISTORY_URL,
        params=query_params,
        headers={"Accept-Language": language},
    )

    assert response.status_code == 422

    assert_localized_message(
        response.json()["detail"],
        key,
        language,
        **message_params,
    )

    # Invalid filters must be rejected before database access.
    db = history_environment.db

    db.scalars.assert_not_called()
    db.scalar.assert_not_called()
    db.execute.assert_not_called()
    db.commit.assert_not_called()


# =========================================================
# 5. SERVICE-LEVEL VALIDATION ERRORS
# =========================================================

SERVICE_ERROR_CASES = [
    pytest.param(
        {"page": 0},
        "call.history_invalid_page",
        id="invalid-page",
    ),
    pytest.param(
        {"limit": 0},
        "call.history_invalid_limit",
        id="limit-below-minimum",
    ),
    pytest.param(
        {"limit": 101},
        "call.history_invalid_limit",
        id="limit-above-maximum",
    ),
    pytest.param(
        {"call_type": "unsupported"},
        "call.history_invalid_type",
        id="invalid-call-type",
    ),
]


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "service_params, key",
    SERVICE_ERROR_CASES,
)
def test_history_service_validation_all_languages(
    language,
    service_params,
    key,
):
    user = SimpleNamespace(id=uuid4())
    db = MagicMock()

    with pytest.raises(LocalizedHTTPException) as error:
        call_history_service.get_call_history(
            db,
            user,
            **service_params,
        )

    exception = error.value

    assert isinstance(exception, HTTPException)
    assert exception.status_code == 422
    assert exception.message_key == key

    # Direct service exceptions retain their English detail.
    assert exception.detail == translate(key, "en")

    localized_detail = translate(
        exception.message_key,
        language,
        **exception.message_params,
    )

    assert_localized_message(
        localized_detail,
        key,
        language,
    )

    db.scalars.assert_not_called()
    db.scalar.assert_not_called()
    db.execute.assert_not_called()
    db.commit.assert_not_called()


# =========================================================
# 6. REAL CALL DETAILS NOT FOUND
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_real_call_details_not_found_all_languages(
    language,
    history_environment,
):
    db = history_environment.db

    db.execute.return_value.one_or_none.return_value = None

    response = history_environment.client.get(
        DETAILS_URL,
        headers={"Accept-Language": language},
    )

    assert response.status_code == 404

    assert_localized_message(
        response.json()["detail"],
        "call.not_found",
        language,
    )

    db.execute.assert_called_once()

    # Do not retrieve financial records for an unavailable call.
    db.scalars.assert_not_called()
    db.commit.assert_not_called()


# =========================================================
# 7. HOST FINANCIAL DATA PRESERVATION
# =========================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_host_details_financial_data_preserved(
    language,
    history_environment,
    monkeypatch,
):
    host_data = deepcopy(DETAILS_DATA)

    host_data.pop("coins_charged")

    host_data["host_earnings_coins"] = 10

    host_data["participant"]["role"] = "caller"

    host_data["financial_transactions"] = [
        {
            "transaction_type": "earning",
            "amount_coins": 5,
            "status": "pending",
            "created_at": "2026-11-18T10:00:05Z",
        },
    ]

    service = MagicMock(
        return_value={
            "success": True,
            "message": "Call details retrieved successfully",
            "data": host_data,
        }
    )

    monkeypatch.setattr(
        call_history_service,
        "get_call_details",
        service,
    )

    response = history_environment.client.get(
        DETAILS_URL,
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200

    body = response.json()

    assert_localized_message(
        body["message"],
        "call.details_retrieved_success",
        language,
    )

    assert body["data"] == host_data

    assert "coins_charged" not in body["data"]

    assert body["data"]["host_earnings_coins"] == 10

    assert body["data"]["participant"]["role"] == "caller"

    assert (
        body["data"]["financial_transactions"][0]["status"]
        == "pending"
    )


# =========================================================
# 8. ENGLISH FALLBACK
# =========================================================

@pytest.mark.parametrize(
    "header",
    [None, "fr", "unsupported"],
)
def test_history_success_english_fallback(
    header,
    history_environment,
):
    db = history_environment.db

    db.scalars.return_value.all.return_value = []
    db.scalar.return_value = 0
    db.execute.return_value.all.return_value = []

    headers = (
        {"Accept-Language": header}
        if header is not None
        else {}
    )

    response = history_environment.client.get(
        HISTORY_URL,
        headers=headers,
    )

    assert response.status_code == 200

    assert (
        response.json()["message"]
        == "Call history retrieved successfully"
    )


@pytest.mark.parametrize(
    "header",
    [None, "fr", "unsupported"],
)
def test_details_error_english_fallback(
    header,
    history_environment,
):
    db = history_environment.db

    db.execute.return_value.one_or_none.return_value = None

    headers = (
        {"Accept-Language": header}
        if header is not None
        else {}
    )

    response = history_environment.client.get(
        DETAILS_URL,
        headers=headers,
    )

    assert response.status_code == 404

    assert response.json()["detail"] == "Call not found"


# =========================================================
# 9. DYNAMIC EXCEPTION COMPATIBILITY
# =========================================================

def test_history_dynamic_exception_compatibility():
    exception = LocalizedHTTPException(
        422,
        "call.history_timezone_required",
        message_params={"name": "start_date"},
    )

    assert isinstance(exception, HTTPException)

    assert exception.status_code == 422

    assert (
        exception.detail
        == "start_date must include a timezone"
    )

    assert exception.message_params == {
        "name": "start_date",
    }
