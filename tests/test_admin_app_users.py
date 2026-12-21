from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.core.database import Base, get_db
from app.core.recovery_security import create_recovery_token
from app.core.security import create_access_token, create_admin_access_token
from app.api.routes.admin_app_users import _apply_admin_deletion, delete_user
from app.main import app
from app.models.admin_audit_log import AdminAuditLog
from app.models.admin_auth import AdminRefreshToken
from app.models.admin_user import AdminUser
from app.models.call import Call
from app.models.host import Host
from app.models.host_rating import HostRating
from app.models.referral import Referral, ReferralCode
from app.models.refresh_token import RefreshToken
from app.models.user import User
from app.models.user_profile import UserProfile
from app.models.user_report import UserReport
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.services.refresh_token_service import register_refresh_token
from app.services.account_deletion_service import (
    AccountAlreadyDeletedError,
    cancel_account_deletion_with_token,
    finalize_expired_accounts,
)


@pytest.fixture
def admin_user_api(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [
        AdminUser.__table__,
        AdminRefreshToken.__table__,
        AdminAuditLog.__table__,
        User.__table__,
        RefreshToken.__table__,
        Wallet.__table__,
        WalletTransaction.__table__,
        Host.__table__,
        HostRating.__table__,
        Call.__table__,
        UserProfile.__table__,
        UserReport.__table__,
    ]
    Base.metadata.create_all(engine, tables=tables)

    # The production referral-code model uses a PostgreSQL regex constraint.
    # These minimal SQLite tables are enough for the read-only profile queries.
    with engine.begin() as connection:
        connection.exec_driver_sql(
            "CREATE TABLE referral_codes ("
            "id CHAR(32) PRIMARY KEY, user_id CHAR(32) NOT NULL, "
            "referral_code VARCHAR(10) NOT NULL, is_active BOOLEAN NOT NULL, "
            "created_at DATETIME NOT NULL)"
        )
        connection.exec_driver_sql(
            "CREATE TABLE referrals ("
            "id CHAR(32) PRIMARY KEY, referrer_user_id CHAR(32) NOT NULL, "
            "referred_user_id CHAR(32) NOT NULL, referral_code VARCHAR(10) NOT NULL, "
            "status VARCHAR(20) NOT NULL, created_at DATETIME NOT NULL, "
            "qualified_at DATETIME, attribution_source VARCHAR(30), attribution_campaign VARCHAR(100), "
            "rewarded_at DATETIME, rejected_at DATETIME, rejection_reason VARCHAR(60), expired_at DATETIME, "
            "flagged BOOLEAN NOT NULL DEFAULT 0, flag_reasons JSON NOT NULL DEFAULT '[]', ip_hash VARCHAR(64), "
            "referred_identity_hash VARCHAR(64), reviewed_by_admin_id CHAR(32), reviewed_at DATETIME, "
            "updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP)"
        )

    with Session(engine, expire_on_commit=False) as db:
        def override_db():
            yield db

        monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
        client = TestClient(app)
        admin = AdminUser(
            id=uuid4(),
            email="root@example.com",
            hashed_password="unused-in-this-test",
            name="Root",
            role="super_admin",
            is_active=True,
        )
        user = User(
            id=uuid4(),
            email="user@example.com",
            google_id="google-user-1",
            name="Sample User",
            phone="+15550001111",
            preferred_language="en",
            is_active=True,
            token_version=0,
            created_at=datetime.now(timezone.utc),
        )
        other = User(
            id=uuid4(),
            email="other@example.com",
            google_id="google-user-2",
            name="Other Person",
            phone="+16660002222",
            preferred_language="hi",
            is_active=True,
            token_version=0,
            created_at=datetime.now(timezone.utc) - timedelta(days=10),
        )
        blocked = User(
            id=uuid4(),
            email="blocked@example.com",
            google_id="google-user-blocked",
            name="Blocked User",
            phone="+17770003333",
            preferred_language="en",
            is_active=True,
            blocked_at=datetime.now(timezone.utc) - timedelta(days=1),
            token_version=1,
            created_at=datetime.now(timezone.utc) - timedelta(days=2),
        )
        db.add_all([admin, user, other, blocked])
        db.flush()
        wallet = Wallet(user_id=user.id, balance_coins=45)
        zero_wallet = Wallet(user_id=other.id, balance_coins=0)
        db.add_all([wallet, zero_wallet])
        db.commit()

        try:
            yield client, db, admin, user, wallet, other, blocked
        finally:
            client.close()
            app.dependency_overrides.pop(get_db, None)
    engine.dispose()


def admin_headers(admin):
    return {"Authorization": f"Bearer {create_admin_access_token(admin.id)}"}


def user_headers(user, token_version=None):
    version = user.token_version if token_version is None else token_version
    return {
        "Authorization": f"Bearer {create_access_token(user.id, token_version=version)}"
    }


def test_user_list_filters_export_and_openapi(admin_user_api):
    client, db, admin, user, wallet, other, blocked_user = admin_user_api
    headers = admin_headers(admin)

    response = client.get(
        "/api/v1/admin/users",
        headers=headers,
        params={
            "search": "Sample",
            "has_wallet_balance": True,
            "page": 1,
            "limit": 10,
            "sort_by": "name",
            "sort_order": "asc",
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["data"]["items"][0]["id"] == str(user.id)
    assert response.json()["data"]["pagination"]["total"] == 1

    by_id = client.get(
        "/api/v1/admin/users",
        headers=headers,
        params={"search": str(user.id)},
    )
    assert by_id.status_code == 200
    assert len(by_id.json()["data"]["items"]) == 1

    exported = client.get(
        "/api/v1/admin/users/export",
        headers=headers,
        params={"search": "Sample", "has_wallet_balance": True},
    )
    assert exported.status_code == 200
    assert exported.headers["content-type"].startswith("text/csv")
    assert "user@example.com" in exported.text
    assert "id,name,email,phone,status,preferred_language,created_at,wallet_balance_coins" in exported.text
    assert db.query(AdminAuditLog).filter_by(action="user.list").count() >= 2
    assert db.query(AdminAuditLog).filter_by(action="user.export").count() == 1

    schema = client.get("/openapi.json").json()
    expected_paths = {
        "/api/v1/admin/users",
        "/api/v1/admin/users/export",
        "/api/v1/admin/users/{user_id}",
        "/api/v1/admin/users/{user_id}/calls",
        "/api/v1/admin/users/{user_id}/transactions",
    }
    assert expected_paths.issubset(schema["paths"])
    expected_operations = {
        ("get", "/api/v1/admin/users"),
        ("get", "/api/v1/admin/users/export"),
        ("get", "/api/v1/admin/users/{user_id}"),
        ("get", "/api/v1/admin/users/{user_id}/calls"),
        ("get", "/api/v1/admin/users/{user_id}/transactions"),
        ("post", "/api/v1/admin/users/{user_id}/block"),
        ("post", "/api/v1/admin/users/{user_id}/unblock"),
        ("patch", "/api/v1/admin/users/{user_id}"),
        ("delete", "/api/v1/admin/users/{user_id}"),
    }
    for method, path in expected_operations:
        operation = schema["paths"][path][method]
        assert operation.get("summary")
        assert len(operation.get("description", "")) >= 30
        assert "Bearer access token" in operation["description"]
        assert operation.get("security")
        assert all(parameter.get("description") for parameter in operation.get("parameters", []))
        assert "401" in operation["responses"]
        success_content = operation["responses"].get("200", {}).get("content", {})
        if path.endswith("/export"):
            assert success_content["text/csv"].get("example")
        else:
            success_json = success_content["application/json"]
            response_schema = success_json["schema"]
            if "$ref" in response_schema:
                response_name = response_schema["$ref"].rsplit("/", 1)[-1]
                response_schema = schema["components"]["schemas"][response_name]
            assert success_json.get("example") or success_json.get("examples") or response_schema.get("examples")
        if method in {"post", "patch"} and path.endswith(("/block", "{user_id}")):
            body_schema = operation["requestBody"]["content"]["application/json"]["schema"]
            if "$ref" in body_schema:
                model_name = body_schema["$ref"].rsplit("/", 1)[-1]
                body_schema = schema["components"]["schemas"][model_name]
            assert body_schema.get("examples")


@pytest.mark.parametrize(
    ("search", "expected_id"),
    [
        ("Sample", "user"),
        ("user@example.com", "user"),
        ("+15550001111", "user"),
        ("not-a-real-user", None),
    ],
)
def test_user_search_fields_and_unknown_term(admin_user_api, search, expected_id):
    client, db, admin, user, wallet, other, blocked = admin_user_api
    response = client.get(
        "/api/v1/admin/users",
        headers=admin_headers(admin),
        params={"search": search},
    )
    assert response.status_code == 200, response.text
    ids = [item["id"] for item in response.json()["data"]["items"]]
    assert (str(user.id) in ids) is (expected_id == "user")


def test_list_filters_date_language_wallet_sort_and_pages(admin_user_api):
    client, db, admin, user, wallet, other, blocked = admin_user_api
    headers = admin_headers(admin)

    cases = [
        ({"status": "active"}, {str(user.id), str(other.id)}),
        ({"status": "blocked"}, {str(blocked.id)}),
        ({"status": "inactive"}, set()),
        ({"language": "hi"}, {str(other.id)}),
        ({"has_wallet_balance": True}, {str(user.id)}),
        ({"has_wallet_balance": False}, {str(other.id), str(blocked.id)}),
        ({"signup_from": user.created_at.date().isoformat()}, {str(user.id)}),
        ({"signup_to": other.created_at.date().isoformat()}, {str(other.id)}),
    ]
    for params, expected in cases:
        response = client.get("/api/v1/admin/users", headers=headers, params=params)
        assert response.status_code == 200, (params, response.text)
        actual = {item["id"] for item in response.json()["data"]["items"]}
        assert actual == expected
        assert response.json()["data"]["pagination"]["total"] == len(expected)

    first = client.get(
        "/api/v1/admin/users",
        headers=headers,
        params={"page": 1, "limit": 1, "sort_by": "name", "sort_order": "asc"},
    ).json()["data"]
    second = client.get(
        "/api/v1/admin/users",
        headers=headers,
        params={"page": 2, "limit": 1, "sort_by": "name", "sort_order": "asc"},
    ).json()["data"]
    descending = client.get(
        "/api/v1/admin/users",
        headers=headers,
        params={"sort_by": "name", "sort_order": "desc"},
    ).json()["data"]["items"]
    assert first["pagination"]["total"] == 3
    assert first["items"][0]["id"] != second["items"][0]["id"]
    assert descending[0]["name"] == "Sample User"

    assert client.get(
        "/api/v1/admin/users", headers=headers, params={"page": 0}
    ).status_code == 422
    assert client.get(
        "/api/v1/admin/users", headers=headers, params={"sort_by": "phone"}
    ).status_code == 422


def test_csv_export_all_matches_empty_results_and_formula_injection(admin_user_api):
    client, db, admin, user, wallet, other, blocked = admin_user_api
    headers = admin_headers(admin)
    user.name = "=HYPERLINK('https://bad.example')"
    db.commit()

    exported = client.get("/api/v1/admin/users/export", headers=headers)
    assert exported.status_code == 200
    assert len(exported.text.splitlines()) == 4
    assert "'=HYPERLINK" in exported.text

    empty = client.get(
        "/api/v1/admin/users/export",
        headers=headers,
        params={"search": "nobody-matches-this"},
    )
    assert empty.status_code == 200
    assert len(empty.text.splitlines()) == 1


def test_admin_endpoints_reject_missing_invalid_and_app_user_tokens(admin_user_api):
    client, db, admin, user, wallet, other, blocked = admin_user_api
    path = "/api/v1/admin/users"
    assert client.get(path).status_code == 401
    assert client.get(path, headers={"Authorization": "Bearer invalid"}).status_code == 401
    assert client.get(path, headers=user_headers(user)).status_code == 401

    finance = AdminUser(
        id=uuid4(), email="finance@example.com", hashed_password="unused",
        name="Finance", role="finance", is_active=True,
    )
    db.add(finance)
    db.commit()
    assert client.get(path, headers=admin_headers(finance)).status_code == 403

    detail = client.get(
        f"/api/v1/admin/users/{uuid4()}",
        headers=admin_headers(admin),
    )
    assert detail.status_code == 404


def test_detail_and_history_routes(admin_user_api):
    client, db, admin, user, wallet, other, blocked = admin_user_api
    headers = admin_headers(admin)

    profile = UserProfile(
        user_id=user.id,
        username="sample_user",
        date_of_birth=date(1990, 1, 2),
        gender="unspecified",
        bio="Sample profile",
    )
    owner_code = ReferralCode(
        user_id=user.id,
        referral_code="TARGETCODE",
        is_active=True,
        created_at=datetime.now(timezone.utc),
    )
    inbound_referral = Referral(
        referrer_user_id=other.id,
        referred_user_id=user.id,
        referral_code="TARGETCODE",
        status="registered",
        created_at=datetime.now(timezone.utc),
    )
    report = UserReport(
        reported_user_id=user.id,
        reporter_id=other.id,
        reason="harassment",
        description="Test report",
        status="pending",
    )
    host_for_other = Host(
        user_id=other.id,
        display_name="Other host",
        is_active=True,
        audio_enabled=True,
        audio_coins_per_minute=10,
    )
    host_for_user = Host(
        user_id=user.id,
        display_name="Sample host",
        is_active=True,
        audio_enabled=True,
        audio_coins_per_minute=10,
    )
    db.add_all([profile, owner_code, inbound_referral, report, host_for_other, host_for_user])
    db.flush()

    caller_call = Call(
        caller_id=user.id,
        host_id=host_for_other.id,
        room_name=f"admin-history-{uuid4().hex}",
        call_type="audio",
        status="ended",
        coins_per_minute=10,
        coins_charged=20,
        host_earnings_coins=10,
        platform_revenue_coins=10,
        duration_seconds=120,
    )
    host_call = Call(
        caller_id=other.id,
        host_id=host_for_user.id,
        room_name=f"admin-host-history-{uuid4().hex}",
        call_type="video",
        status="ended",
        coins_per_minute=10,
        coins_charged=10,
        host_earnings_coins=5,
        platform_revenue_coins=5,
        duration_seconds=60,
    )
    db.add_all([caller_call, host_call])
    db.flush()
    transaction = WalletTransaction(
        wallet_id=wallet.id,
        user_id=user.id,
        call_id=caller_call.id,
        transaction_type="debit",
        amount_coins=10,
        balance_before=55,
        balance_after=45,
        description="Call charge",
        idempotency_key=f"admin-test-{uuid4().hex}",
    )
    other_transaction = WalletTransaction(
        wallet_id=db.query(Wallet).filter_by(user_id=other.id).one().id,
        user_id=other.id,
        transaction_type="purchase",
        amount_coins=10,
        balance_before=0,
        balance_after=10,
        description="Other user's purchase",
        idempotency_key=f"admin-other-{uuid4().hex}",
    )
    db.add_all([transaction, other_transaction])
    db.commit()

    detail = client.get(f"/api/v1/admin/users/{user.id}", headers=headers)
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["profile_picture"] is None
    assert detail.json()["data"]["username"] == "sample_user"
    assert detail.json()["data"]["wallet_balance_coins"] == 45
    assert detail.json()["data"]["call_count"] == 2
    assert detail.json()["data"]["call_minutes"] == 3.0
    assert detail.json()["data"]["referral"]["referred_by_user_id"] == str(other.id)
    assert detail.json()["data"]["referral"]["active_codes"] == ["TARGETCODE"]
    assert detail.json()["data"]["reports_against_user_count"] == 1

    calls = client.get(
        f"/api/v1/admin/users/{user.id}/calls",
        headers=headers,
        params={"page": 1, "limit": 1},
    )
    transactions = client.get(
        f"/api/v1/admin/users/{user.id}/transactions",
        headers=headers,
        params={"page": 1, "limit": 1},
    )
    assert calls.status_code == 200, calls.text
    assert transactions.status_code == 200, transactions.text
    assert calls.json()["data"]["pagination"]["total"] == 2
    assert transactions.json()["data"]["pagination"]["total"] == 1
    assert calls.json()["data"]["items"][0]["id"] in {
        str(caller_call.id), str(host_call.id)
    }
    all_calls = client.get(
        f"/api/v1/admin/users/{user.id}/calls",
        headers=headers,
        params={"page": 1, "limit": 10},
    )
    assert all_calls.status_code == 200, all_calls.text
    call_host_ids = {
        item["id"]: item["host_id"]
        for item in all_calls.json()["data"]["items"]
    }
    assert host_for_other.id != other.id
    assert host_for_user.id != user.id
    assert call_host_ids == {
        str(caller_call.id): str(host_for_other.id),
        str(host_call.id): str(host_for_user.id),
    }
    assert transactions.json()["data"]["items"][0]["id"] == str(transaction.id)
    assert db.query(AdminAuditLog).filter_by(action="user.detail.read").count() == 1
    assert db.query(AdminAuditLog).filter_by(action="user.calls.read").count() == 2
    assert db.query(AdminAuditLog).filter_by(action="user.transactions.read").count() == 1


def test_block_revokes_tokens_and_unblock_requires_fresh_login(admin_user_api, monkeypatch):
    client, db, admin, user, wallet, other, blocked = admin_user_api
    headers = admin_headers(admin)
    old_access = create_access_token(user.id, token_version=user.token_version)
    old_refresh = register_refresh_token(db, user.id)
    db.commit()

    blocked = client.post(
        f"/api/v1/admin/users/{user.id}/block",
        headers=headers,
        json={"reason": "Policy violation"},
    )
    assert blocked.status_code == 200, blocked.text
    assert db.query(RefreshToken).filter_by(user_id=user.id).one().revoked_at is not None
    assert db.query(AdminAuditLog).filter_by(action="user.block").count() == 1

    api_call = client.get("/api/v1/auth/me", headers=user_headers(user, 0))
    assert api_call.status_code == 403
    assert api_call.json()["detail"] == "This account is blocked."

    refresh = client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": old_refresh},
    )
    assert refresh.status_code == 403
    assert refresh.json()["detail"] == "This account is blocked."
    assert client.post(
        f"/api/v1/calls/start",
        headers={"Authorization": f"Bearer {old_access}"},
        json={"host_id": str(uuid4()), "call_type": "audio"},
    ).status_code == 403

    from app.api.routes import auth as auth_routes

    monkeypatch.setattr(
        auth_routes,
        "verify_google_token",
        lambda _token: {
            "google_id": user.google_id,
            "email": user.email,
            "name": user.name,
        },
    )
    blocked_login = client.post("/api/v1/auth/google", json={"id_token": "verified-test-token"})
    assert blocked_login.status_code == 403
    assert blocked_login.json()["detail"] == "This account is blocked."

    unblocked = client.post(
        f"/api/v1/admin/users/{user.id}/unblock",
        headers=headers,
    )
    assert unblocked.status_code == 200, unblocked.text

    # The old access token's version stays stale after unblocking.
    stale_access = client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {old_access}"},
    )
    assert stale_access.status_code == 401
    assert client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": old_refresh},
    ).status_code == 401
    fresh_login = client.post(
        "/api/v1/auth/google",
        json={"id_token": "verified-test-token"},
    )
    assert fresh_login.status_code == 200, fresh_login.text
    assert db.get(User, user.id).last_login_at is not None
    fresh_access = fresh_login.json()["tokens"]["access_token"]
    assert client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {fresh_access}"},
    ).status_code == 200
    blank_reason = client.post(
        f"/api/v1/admin/users/{other.id}/block",
        headers=headers,
        json={"reason": "   "},
    )
    assert blank_reason.status_code == 422


def test_missing_or_whitespace_block_reason_is_rejected(admin_user_api):
    client, db, admin, user, wallet, other, blocked = admin_user_api
    headers = admin_headers(admin)
    missing = client.post(f"/api/v1/admin/users/{user.id}/block", headers=headers, json={})
    blank = client.post(
        f"/api/v1/admin/users/{user.id}/block",
        headers=headers,
        json={"reason": "  \t  "},
    )
    assert missing.status_code == 422
    assert blank.status_code == 422
    assert db.query(AdminAuditLog).filter_by(action="user.block").count() == 0


def test_patch_and_soft_delete_preserve_wallet_and_audit(admin_user_api):
    client, db, admin, user, wallet, other, blocked = admin_user_api
    headers = admin_headers(admin)

    updated = client.patch(
        f"/api/v1/admin/users/{user.id}",
        headers=headers,
        json={"name": "Updated", "language": "hi"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["name"] == "Updated"
    assert updated.json()["data"]["preferred_language"] == "hi"
    assert client.patch(
        f"/api/v1/admin/users/{user.id}",
        headers=headers,
        json={"is_active": False},
    ).status_code == 422
    assert client.patch(
        f"/api/v1/admin/users/{user.id}",
        headers=headers,
        json={"language": "xx"},
    ).status_code == 422

    # Financial/call data remain after anonymisation.
    other_host = Host(
        user_id=other.id,
        display_name="Preserved host",
        is_active=True,
        audio_enabled=True,
        audio_coins_per_minute=10,
    )
    # The user already has a wallet. Seed linked records before deletion.
    existing_host = db.query(Host).filter_by(user_id=other.id).first()
    if existing_host is None:
        db.add(other_host)
        db.flush()
        preserved_call = Call(
            caller_id=user.id,
            host_id=other_host.id,
            room_name=f"preserve-{uuid4().hex}",
            call_type="audio",
            status="ended",
            coins_per_minute=10,
            coins_charged=2,
            host_earnings_coins=1,
            platform_revenue_coins=1,
            duration_seconds=30,
        )
        db.add(preserved_call)
        db.flush()
        preserved_transaction = WalletTransaction(
            wallet_id=wallet.id,
            user_id=user.id,
            call_id=preserved_call.id,
            transaction_type="debit",
            amount_coins=1,
            balance_before=46,
            balance_after=45,
            idempotency_key=f"preserve-{uuid4().hex}",
        )
        db.add(preserved_transaction)
        db.commit()
    else:
        preserved_call = db.query(Call).filter_by(caller_id=user.id).first()
        preserved_transaction = db.query(WalletTransaction).filter_by(user_id=user.id).first()

    deleted = client.delete(f"/api/v1/admin/users/{user.id}", headers=headers)
    assert deleted.status_code == 200, deleted.text
    stored = db.get(User, user.id)
    assert stored.deleted_at is not None
    assert stored.email.endswith("@invalid.talkbee")
    assert db.query(Wallet).filter_by(user_id=user.id).count() == 1
    assert db.get(Call, preserved_call.id) is not None
    assert db.get(WalletTransaction, preserved_transaction.id) is not None
    assert db.query(AdminAuditLog).filter_by(action="user.update").count() == 1
    assert db.query(AdminAuditLog).filter_by(action="user.delete").count() == 1


@pytest.mark.parametrize(
    "cutoff",
    [
        None,
        datetime(2000, 1, 1),
        datetime(2100, 1, 1),
        datetime(2000, 1, 1, tzinfo=timezone.utc),
        datetime(2100, 1, 1, tzinfo=timezone.utc),
        datetime(2000, 1, 1, tzinfo=timezone(timedelta(hours=5, minutes=30))),
        datetime(2100, 1, 1, tzinfo=timezone(timedelta(hours=5, minutes=30))),
    ],
)
def test_admin_delete_preserves_latest_utc_token_cutoff(cutoff):
    user = User(
        id=uuid4(), is_active=True, is_deletion_requested=False, token_version=0,
        tokens_invalidated_at=cutoff,
    )
    db = Mock()
    db.execute.return_value.scalar_one_or_none.return_value = user
    db.get.return_value = None

    deleted_user, _before = _apply_admin_deletion(db, user.id)

    expected = user.deleted_at
    if cutoff is not None:
        normalized = (
            cutoff.replace(tzinfo=timezone.utc)
            if cutoff.tzinfo is None else cutoff.astimezone(timezone.utc)
        )
        expected = max(expected, normalized)
    assert deleted_user.tokens_invalidated_at == expected
    assert deleted_user.tokens_invalidated_at.tzinfo is timezone.utc


def test_admin_delete_supersedes_pending_deletion_and_rejects_recovery(
    admin_user_api,
):
    client, db, admin, user, wallet, other, blocked = admin_user_api
    headers = admin_headers(admin)
    requested_at = datetime.now(timezone.utc) - timedelta(days=32)
    user.is_deletion_requested = True
    user.deletion_requested_at = requested_at
    user.scheduled_deletion_at = requested_at + timedelta(days=30)
    user.deletion_reason = "privacy_concern"
    user.deletion_feedback = "Pending request feedback"
    user.tokens_invalidated_at = requested_at
    recovery_token = create_recovery_token(user.id, requested_at)
    old_access = create_access_token(user.id, token_version=user.token_version)
    old_refresh = register_refresh_token(db, user.id)
    db.commit()

    response = client.delete(
        f"/api/v1/admin/users/{user.id}",
        headers=headers,
    )

    assert response.status_code == 200, response.text
    db.refresh(user)
    assert user.is_deletion_requested is False
    assert user.deletion_requested_at is None
    assert user.scheduled_deletion_at is None
    assert user.deletion_reason is None
    assert user.deletion_feedback is None
    assert user.deleted_at is not None
    assert user.is_active is False
    assert user.tokens_invalidated_at >= user.deleted_at
    assert user.token_version == 1
    assert db.query(RefreshToken).filter_by(user_id=user.id).one().revoked_at is not None
    assert db.query(AdminAuditLog).filter_by(action="user.delete").count() == 1

    assert finalize_expired_accounts(db) == 0
    with pytest.raises(AccountAlreadyDeletedError):
        cancel_account_deletion_with_token(db, recovery_token)

    assert client.get(
        "/api/v1/auth/me",
        headers={"Authorization": f"Bearer {old_access}"},
    ).status_code == 403
    assert client.post(
        "/api/v1/auth/refresh",
        json={"refresh_token": old_refresh},
    ).status_code == 401


def test_admin_delete_rolls_back_without_audit_when_commit_fails(
    admin_user_api, monkeypatch,
):
    _client, db, admin, user, wallet, other, blocked = admin_user_api
    monkeypatch.setattr(
        db,
        "commit",
        Mock(side_effect=RuntimeError("simulated commit failure")),
    )

    with pytest.raises(RuntimeError, match="simulated commit failure"):
        delete_user(
            request=SimpleNamespace(client=None),
            user_id=user.id,
            db=db,
            admin=admin,
        )

    db.rollback()
    db.refresh(user)
    assert user.deleted_at is None
    assert user.is_active is True
    assert user.token_version == 0
    assert db.query(AdminAuditLog).filter_by(action="user.delete").count() == 0


def test_support_can_block_but_cannot_edit_or_delete(admin_user_api):
    client, db, admin, user, wallet, other, blocked = admin_user_api
    support = AdminUser(
        id=uuid4(),
        email="support@example.com",
        hashed_password="unused-in-this-test",
        name="Support",
        role="support",
        is_active=True,
    )
    db.add(support)
    db.commit()
    headers = admin_headers(support)

    blocked = client.post(
        f"/api/v1/admin/users/{user.id}/block",
        headers=headers,
        json={"reason": "Abuse"},
    )
    assert blocked.status_code == 200, blocked.text
    assert client.patch(
        f"/api/v1/admin/users/{user.id}",
        headers=headers,
        json={"name": "No"},
    ).status_code == 403
    assert client.delete(
        f"/api/v1/admin/users/{user.id}",
        headers=headers,
    ).status_code == 403
