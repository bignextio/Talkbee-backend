"""HTTP contract tests using real services and an isolated mock database."""
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError, StatementError

from app.main import app
from app.api.routes import account_deletion as routes
from app.core.database import engine, get_db
from app.core.dependencies import get_current_user
from app.core.localization import translate
from app.core.recovery_security import create_recovery_token
from app.models.user import User

BASE = '/api/v1/account'
LANGUAGES = ['en', 'ml', 'kn', 'hi', 'ta', 'te']


def test_application_engine_hides_bound_parameters():
    assert engine.hide_parameters is True


@pytest.fixture
def user():
    return User(id=uuid4(), google_id='recovery-test', email='recovery@example.test',
                is_active=True, is_deletion_requested=False, suspended_until=None,
                deleted_at=None)

@pytest.fixture
def db(user):
    session = Mock()
    session.execute.return_value.scalar_one_or_none.return_value = user
    def scalar_result(statement):
        entity = statement.column_descriptions[0].get("entity")

        if entity is User:
            return session.scalar.return_value

        from app.models.call import Call

        if entity is Call:
            return None

        raise AssertionError(
            f"Unexpected scalar query entity: {entity}"
        )

    session.scalar.return_value = user.id
    session.scalar.side_effect = scalar_result
    return session

@pytest.fixture
def client(monkeypatch, db, user):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: db)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: user)
    monkeypatch.setattr(routes, 'verify_google_token', Mock(return_value={
        'google_id': user.google_id, 'issued_at': int(datetime.now(timezone.utc).timestamp())}))
    otp = Mock(spec_set=["consume_authorization", "verify_otp"])
    monkeypatch.setitem(app.dependency_overrides, routes.get_account_deletion_otp_service, lambda: otp)
    c = TestClient(app)
    c.otp = otp
    try:
        yield c
    finally:
        c.close()

@pytest.fixture
def pending(user):
    user.is_deletion_requested = True
    user.deletion_requested_at = datetime.now(timezone.utc) - timedelta(minutes=2)
    user.scheduled_deletion_at = user.deletion_requested_at + timedelta(days=30)
    user.deletion_reason = 'privacy_concern'
    user.tokens_invalidated_at = user.deletion_requested_at
    return user

@pytest.mark.parametrize('language', LANGUAGES)
def test_delete_request(client, db, user, language):
    r = client.post(BASE+'/delete-request', json={'deletion_authorization_token':'a' * 43, 'reason':'privacy_concern'}, headers={'Accept-Language':language})
    assert r.status_code == 200, r.text
    assert r.json()['message'] == translate('account_deletion.request_success', language)
    assert r.json()['data']['days_remaining'] == 30
    client.otp.consume_authorization.assert_called_once_with(user=user, authorization_token="a" * 43)
    assert user.is_deletion_requested is True
    db.commit.assert_called_once()


def test_active_status(client, db):
    r = client.get(BASE+'/deletion-status')
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    assert r.headers["pragma"] == "no-cache"
    assert r.headers["expires"] == "0"
    assert r.json()['data']['status'] == 'active'
    db.commit.assert_not_called()

@pytest.mark.parametrize('language', LANGUAGES)
def test_recovery_flow(client, db, pending, language):
    headers = {'Accept-Language':language}
    r = client.post(BASE+'/recovery-status', json={'id_token':'mock-google'}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.headers['Cache-Control'] == 'no-store'
    body = r.json()
    assert body['message'] == translate('account_deletion.recovery_status_success', language)
    assert body['data']['recovery_token_expires_in'] == 300
    token = body['data']['recovery_token']
    assert token
    db.commit.assert_not_called()
    cutoff = pending.tokens_invalidated_at
    r = client.post(BASE+'/cancel-deletion', json={'recovery_token':token}, headers=headers)
    assert r.status_code == 200, r.text
    assert r.json()['message'] == translate('account_deletion.recovery_success', language)
    assert r.json()['data']['requires_login'] is True
    assert pending.is_deletion_requested is False
    assert pending.tokens_invalidated_at == cutoff
    db.commit.assert_called_once()
    r = client.post(BASE+'/cancel-deletion', json={'recovery_token':token}, headers=headers)
    assert r.status_code == 409, r.text
    db.commit.assert_called_once()


def test_blocked_user_can_recover_without_receiving_a_session(
    client, pending
):
    """Recovery preserves the administrative block and requires fresh login."""

    blocked_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    pending.blocked_at = blocked_at

    status = client.post(
        BASE + "/recovery-status",
        json={"id_token": "mock-google"},
    )
    assert status.status_code == 200, status.text
    recovery_token = status.json()["data"]["recovery_token"]
    assert recovery_token

    recovered = client.post(
        BASE + "/cancel-deletion",
        json={"recovery_token": recovery_token},
    )
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["data"]["requires_login"] is True
    assert "access_token" not in recovered.json()["data"]
    assert "refresh_token" not in recovered.json()["data"]
    assert pending.blocked_at == blocked_at
    assert pending.is_deletion_requested is False

@pytest.mark.parametrize('language', LANGUAGES)
def test_invalid_token(client, db, language):
    r = client.post(BASE+'/cancel-deletion', json={'recovery_token':'invalid'}, headers={'Accept-Language':language})
    assert r.status_code == 401
    assert r.json()['detail'] == translate('auth.unauthorized', language)
    db.commit.assert_not_called()
    db.rollback.assert_called_once()

@pytest.mark.parametrize('path,body', [
    ('delete-request', {}), ('delete-request', {'reason':'invalid'}),
    ('delete-request', {'reason':'other','feedback':' '}),
    ('delete-request', {'reason':'other','user_id':'unexpected'}),
    ('recovery-status', {}), ('recovery-status', {'id_token':''}),
    ('cancel-deletion', {}), ('cancel-deletion', {'id_token':'old-contract'}),
    ('cancel-deletion', {'recovery_token':''}),
])
def test_validation(client, db, path, body):
    r = client.post(BASE+'/'+path, json=body)
    assert r.status_code == 422, r.text
    db.commit.assert_not_called()


def test_stale_google_token(client, db, pending):
    routes.verify_google_token.return_value['issued_at'] = int(pending.deletion_requested_at.timestamp())
    r = client.post(BASE+'/recovery-status', json={'id_token':'mock-google'})
    assert r.status_code == 401
    db.rollback.assert_called_once()


def test_unknown_google_user(client, db):
    db.scalar.return_value = None
    r = client.post(BASE+'/recovery-status', json={'id_token':'mock-google'})
    assert r.status_code == 404
    db.commit.assert_not_called()


def test_expired_recovery(client, db, pending):
    pending.deletion_requested_at -= timedelta(days=31)
    pending.scheduled_deletion_at -= timedelta(days=31)
    r = client.post(BASE+'/recovery-status', json={'id_token':'mock-google'})
    assert r.status_code == 200
    assert r.json()['data']['recovery_token'] is None
    token = create_recovery_token(pending.id, pending.deletion_requested_at)
    r = client.post(BASE+'/cancel-deletion', json={'recovery_token':token})
    assert r.status_code == 410
    db.commit.assert_not_called()


def test_database_failure(client, db):
    db.execute.side_effect = SQLAlchemyError('simulated database failure')
    r = client.post(BASE+'/delete-request', json={'deletion_authorization_token':'a' * 43, 'reason':'other'})
    assert r.status_code == 503
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    assert 'simulated database failure' not in r.text


@pytest.mark.parametrize("endpoint,operation,payload", [
    ("delete-request", "request_account_deletion",
     {"reason": "privacy_concern", "deletion_authorization_token": "a" * 43}),
    ("deletion-status", "get_account_deletion_status", None),
    ("recovery-status", "_get_verified_google_identity", {"id_token": "synthetic-id"}),
    ("cancel-deletion", "cancel_account_deletion_with_token", {"recovery_token": "synthetic-recovery"}),
])
def test_database_errors_are_private(client, db, caplog, monkeypatch, endpoint, operation, payload):
    failure = StatementError(
        "synthetic-database-error", "SELECT synthetic_private_column",
        {"email": "private@example.test", "token": "synthetic-private-token"},
        ValueError("synthetic-driver-credential"),
    )
    monkeypatch.setattr(routes, operation, Mock(side_effect=failure))
    path = f"{BASE}/{endpoint}"
    response = client.get(path) if payload is None else client.post(path, json=payload)
    assert response.status_code == 503
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["expires"] == "0"
    records = [record for record in caplog.records if record.name == routes.logger.name]
    assert records and all(record.exc_info is None for record in records)
    for marker in ["synthetic", "private@example.test", "a" * 43]:
        assert marker not in caplog.text + response.text


def test_deletion_status_unauthenticated(client, monkeypatch):
    monkeypatch.delitem(app.dependency_overrides, get_current_user)
    response = client.get(BASE + "/deletion-status")
    assert response.status_code == 401
    assert response.headers["cache-control"] == "no-store"


# ============================================================
# Active-call account deletion protection
# ============================================================

@pytest.mark.parametrize("language", LANGUAGES)
def test_active_call_blocks_deletion(
    client, db, user, language, monkeypatch
):
    from app.models.call import Call
    from app.services import account_deletion_service as service

    active_call_id = uuid4()
    original_scalar = db.scalar.side_effect

    def scalar_with_active_call(statement):
        entity = statement.column_descriptions[0].get("entity")

        if entity is Call:
            return active_call_id

        return original_scalar(statement)

    db.scalar.side_effect = scalar_with_active_call

    revoke_tokens = Mock()
    queue_notification = Mock()

    monkeypatch.setattr(
        service,
        "revoke_all_refresh_tokens",
        revoke_tokens,
    )

    monkeypatch.setattr(
        service,
        "queue_deletion_request_notifications",
        queue_notification,
    )

    fields = (
        "is_active",
        "is_deletion_requested",
        "deletion_requested_at",
        "scheduled_deletion_at",
        "deletion_reason",
        "deletion_feedback",
        "deleted_at",
        "tokens_invalidated_at",
        "updated_at",
    )

    before = {
        field: getattr(user, field)
        for field in fields
    }

    response = client.post(
        BASE + "/delete-request",
        json={"deletion_authorization_token": "a" * 43, "reason": "privacy_concern"},
        headers={"Accept-Language": language},
    )

    assert response.status_code == 409, response.text

    assert response.json()["detail"] == translate(
        "account_deletion.active_call",
        language,
    )

    after = {
        field: getattr(user, field)
        for field in fields
    }

    assert after == before

    db.commit.assert_not_called()
    db.rollback.assert_called_once()
    db.flush.assert_not_called()
    db.add.assert_not_called()

    client.otp.consume_authorization.assert_not_called()
    revoke_tokens.assert_not_called()
    queue_notification.assert_not_called()


def test_delete_request_documents_active_call_conflict():
    operation = app.openapi()["paths"][
        BASE + "/delete-request"
    ]["post"]

    assert "409" in operation["responses"]


def test_swagger_verification_flow():
    from app.core.swagger import get_section_openapi

    schema = get_section_openapi(app, "account-deletion")
    assert "OTP" in schema["info"]["description"]
    for endpoint in ("send-deletion-otp", "verify-deletion-otp", "delete-request"):
        assert "post" in schema["paths"][BASE + "/" + endpoint]
    models = schema["components"]["schemas"]
    assert "deletion_authorization_token" in models["AccountDeletionRequest"]["required"]
    from app.schemas.account_deletion_otp import SendDeletionOTPResponse, VerifyDeletionOTPResponse

    for response_model in (SendDeletionOTPResponse, VerifyDeletionOTPResponse):
        example = models[response_model.__name__]["examples"][0]
        assert response_model.model_validate(example).success


@pytest.mark.parametrize("status", [200, 422, 503, 500])
def test_sensitive_cors(client, status, caplog):
    from app.services.account_deletion_otp_store import OTPStorageUnavailableError

    origin = "http://localhost:3000"
    path = BASE + "/verify-deletion-otp"
    preflight = client.options(path, headers={
        "Origin": origin, "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": "authorization,content-type",
    })
    assert preflight.status_code == 200
    assert preflight.headers["access-control-allow-origin"] == origin
    client.otp.verify_otp.return_value = "a" * 43
    if status in (503, 500):
        error = OTPStorageUnavailableError if status == 503 else RuntimeError
        client.otp.verify_otp.side_effect = error("private-test-marker")
    code = "private-test-marker" if status == 422 else "000012"
    response = client.post(path, json={"otp": code}, headers={"Origin": origin})
    assert response.status_code == status
    assert response.headers["access-control-allow-origin"] == origin
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["pragma"] == "no-cache"
    assert response.headers["expires"] == "0"
    assert "private-test-marker" not in response.text + caplog.text
    assert code not in response.text


def test_untrusted_origin(client):
    response = client.post(BASE + "/verify-deletion-otp", json={},
                           headers={"Origin": "https://example.invalid"})
    assert response.status_code == 422
    assert "access-control-allow-origin" not in response.headers
    assert response.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("path", ["recovery-status", "cancel-deletion"])
def test_recovery_validation_redacts_field_names(client, path):
    response = client.post(BASE + "/" + path, json={"private-test-marker": "private-value"})
    assert response.status_code == 422
    assert "private-test-marker" not in response.text
    assert "private-value" not in response.text
    assert response.headers["cache-control"] == "no-store"
