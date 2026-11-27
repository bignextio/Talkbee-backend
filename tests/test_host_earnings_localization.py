"""Localization tests for the host earnings API."""

from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.database import get_db
from app.core.dependencies import get_current_user
from app.core.localization import load_translations, translate
from app.main import app


LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

ENDPOINT = "/api/v1/hosts/me/earnings"


@pytest.fixture
def earnings_environment():
    user = SimpleNamespace(
        id=uuid4(),
        is_active=True,
    )

    host = SimpleNamespace(
        id=uuid4(),
        user_id=user.id,
    )

    db = MagicMock()

    db.scalar.return_value = host

    db.execute.return_value.all.return_value = [
        ("pending", 30),
        ("available", 70),
    ]

    original_overrides = app.dependency_overrides.copy()

    app.dependency_overrides[get_current_user] = lambda: user
    app.dependency_overrides[get_db] = lambda: db

    try:
        yield SimpleNamespace(
            client=TestClient(app),
            db=db,
            user=user,
            host=host,
        )
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(original_overrides)


@pytest.mark.parametrize("language", LANGUAGES)
def test_host_earnings_success_all_languages(
    earnings_environment,
    language,
):
    env = earnings_environment

    response = env.client.get(
        ENDPOINT,
        headers={"Accept-Language": language},
    )

    assert response.status_code == 200

    assert response.json() == {
        "success": True,
        "data": {
            "total_earned_coins": 100,
            "available_coins": 70,
            "pending_coins": 30,
        },
    }

    env.db.scalar.assert_called_once()
    env.db.execute.assert_called_once()

    env.db.add.assert_not_called()
    env.db.flush.assert_not_called()
    env.db.commit.assert_not_called()


@pytest.mark.parametrize("language", LANGUAGES)
def test_host_earnings_missing_profile_localized(
    earnings_environment,
    language,
):
    env = earnings_environment

    env.db.scalar.return_value = None

    key = "host.profile_not_found"

    assert key in load_translations(language)

    response = env.client.get(
        ENDPOINT,
        headers={"Accept-Language": language},
    )

    expected_message = translate(key, language)

    assert response.status_code == 404

    assert response.json() == {
        "detail": expected_message,
    }

    if language != "en":
        assert expected_message != translate(key, "en")

    env.db.scalar.assert_called_once()
    env.db.execute.assert_not_called()

    env.db.add.assert_not_called()
    env.db.flush.assert_not_called()
    env.db.commit.assert_not_called()