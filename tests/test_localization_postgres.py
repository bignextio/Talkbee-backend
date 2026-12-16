import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session

from app.main import app
from app.core.database import get_db
from app.core.security import create_access_token
from app.core.localization import translate
from app.models.user import User


@pytest.fixture(scope="module")
def postgres_engine():
    database_url = os.getenv("I18N_TEST_DATABASE_URL")

    if not database_url:
        pytest.skip("I18N_TEST_DATABASE_URL is not configured")

    url = make_url(database_url)

    allowed_databases = {
        "talkbee_i18n_test",
        "talkbee_i18n_account_deletion_test",
        "talkbee_account_deletion_test",
    }

    if (
        url.get_backend_name() != "postgresql"
        or url.host not in {"localhost", "127.0.0.1"}
        or url.port != 5432
        or url.database not in allowed_databases
        or url.query
    ):
        pytest.fail(
            "Integration tests require an approved local "
            "localization test database"
        )

    engine = create_engine(database_url)

    try:
        with engine.connect() as connection:
            database_name = connection.execute(
                text("SELECT current_database()")
            ).scalar()

            assert database_name == url.database

        yield engine

    finally:
        engine.dispose()


@pytest.fixture
def db_session(postgres_engine):
    with postgres_engine.connect() as connection:
        transaction = connection.begin()

        session = Session(
            bind=connection,
            join_transaction_mode="create_savepoint",
        )

        try:
            yield session

        finally:
            session.close()
            transaction.rollback()


@pytest.fixture
def language_api(db_session):
    user = User(
        email=f"i18n-test-{uuid4().hex}@example.com",
        is_active=True,
    )

    db_session.add(user)
    db_session.flush()

    user_id = user.id
    token = create_access_token(user_id)

    app.dependency_overrides[get_db] = lambda: db_session

    headers = {
        "Authorization": f"Bearer {token}"
    }

    try:
        yield TestClient(app), db_session, user_id, headers

    finally:
        app.dependency_overrides.pop(get_db, None)


def test_default_language_postgres(db_session):
    user = User(
        email=f"i18n-default-{uuid4().hex}@example.com",
        is_active=True,
    )

    db_session.add(user)
    db_session.flush()

    saved_language = db_session.execute(
        select(User.preferred_language).where(
            User.id == user.id
        )
    ).scalar_one()

    assert saved_language == "en"


@pytest.mark.parametrize(
    "language",
    ["en", "ml", "kn", "hi", "ta", "te"],
)
def test_language_persistence_postgres(language_api, language):
    client, db, user_id, headers = language_api

    response = client.patch(
        "/api/v1/auth/me/language",
        headers={
            **headers,
            "Accept-Language": language,
        },
        json={"preferred_language": language},
    )

    assert response.status_code == 200

    assert response.json()["preferred_language"] == language

    assert response.json()["message"] == translate(
        "auth.language_updated",
        language,
    )

    db.expire_all()

    saved_language = db.execute(
        select(User.preferred_language).where(
            User.id == user_id
        )
    ).scalar_one()

    assert saved_language == language

    profile_response = client.get(
        "/api/v1/auth/me",
        headers=headers,
    )

    assert profile_response.status_code == 200

    assert (
        profile_response.json()["data"]["preferred_language"]
        == language
    )


def test_unsupported_language_postgres(language_api):
    client, db, user_id, headers = language_api

    response = client.patch(
        "/api/v1/auth/me/language",
        headers={
            **headers,
            "Accept-Language": "hi",
        },
        json={"preferred_language": "fr"},
    )

    assert response.status_code == 422

    assert response.json()["detail"] == translate(
        "auth.unsupported_language",
        "hi",
    )

    db.expire_all()

    saved_language = db.execute(
        select(User.preferred_language).where(
            User.id == user_id
        )
    ).scalar_one()

    assert saved_language == "en"
