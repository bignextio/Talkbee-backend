"""Referral API, constraints, signup, billing, concurrency and reward atomicity.

Requires CALLS_TEST_DATABASE_URL pointing to a migrated disposable *_test DB.
"""
from unittest.mock import Mock
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, inspect, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.database import get_db
from app.core.security import create_access_token, create_refresh_token, JWT_SECRET_KEY, JWT_ALGORITHM
from app.main import app
from app.models import Call, Host, User, Wallet
from app.models.referral import Referral, ReferralCode, ReferralReward
from app.models.wallet_transaction import WalletTransaction
from app.services import referral_service
from app.services.billing_service import process_next_billing_interval
from app.services.google_user_service import get_or_create_google_user
from app.services.wallet_service import get_or_create_wallet, record_locked_wallet_change


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("CALLS_TEST_DATABASE_URL")
    if not url:
        pytest.skip("CALLS_TEST_DATABASE_URL is not configured")
    engine = create_engine(url)
    if engine.dialect.name != "postgresql" or not (engine.url.database or "").endswith("_test"):
        pytest.fail("A disposable PostgreSQL database ending in _test is required")
    assert {"referrals", "referral_codes", "referral_rewards"}.issubset(inspect(engine).get_table_names())
    yield engine
    engine.dispose()


def new_user(db, *, eligible=True):
    if eligible:
        user, created = get_or_create_google_user(db, {
            "google_id": uuid4().hex, "email": f"referral-{uuid4().hex}@example.test",
        })
        assert created
        return user
    user = User(email=f"old-{uuid4().hex}@example.test")
    db.add(user)
    db.flush()
    return user


@pytest.fixture
def api(pg_engine):
    with pg_engine.connect() as connection:
        outer = connection.begin()
        db = Session(bind=connection, join_transaction_mode="create_savepoint")
        old_overrides = app.dependency_overrides.copy()
        client = TestClient(app)
        try:
            referrer, referred, stranger = new_user(db, eligible=False), new_user(db), new_user(db, eligible=False)
            db.commit()
            app.dependency_overrides[get_db] = lambda: db
            yield client, db, referrer, referred, stranger
        finally:
            client.close()
            app.dependency_overrides.clear()
            app.dependency_overrides.update(old_overrides)
            db.close()
            outer.rollback()


def headers(user):
    return {"Authorization": f"Bearer {create_access_token(user.id)}"}


def code_for(db, user):
    return db.scalar(select(ReferralCode).where(ReferralCode.user_id == user.id))


def claim(api):
    client, db, referrer, referred, _ = api
    response = client.post("/referrals/claim", json={"referral_code": code_for(db, referrer).referral_code}, headers=headers(referred))
    assert response.status_code == 201, response.text
    return db.scalar(select(Referral).where(Referral.referred_user_id == referred.id))


def make_paid_call(db, referred, referral, *, seconds=65, reconciled=True, charged=True):
    referral.created_at = datetime.now(timezone.utc) - timedelta(minutes=5)
    host_user = new_user(db, eligible=False)
    host = Host(user_id=host_user.id)
    db.add(host)
    db.flush()
    connected = datetime.now(timezone.utc) - timedelta(seconds=seconds + 5)
    call = Call(caller_id=referred.id, host_id=host.id, room_name=uuid4().hex, call_type="audio",
                coins_per_minute=10, status="accepted", connected_at=connected)
    db.add(call)
    db.flush()
    wallet = get_or_create_wallet(db, referred.id)
    if charged:
        record_locked_wallet_change(db, wallet, 100, "credit", uuid4().hex, description="Test opening credit")
        record_locked_wallet_change(db, wallet, 10, "debit", uuid4().hex, call_id=call.id)
        call.coins_charged, call.host_earnings_coins, call.platform_revenue_coins = 10, 5, 5
    call.status = "ended"
    call.ended_at = connected + timedelta(seconds=seconds)
    call.duration_seconds = seconds
    if reconciled:
        call.billing_reconciled_at = datetime.now(timezone.utc)
    db.flush()
    return call


def test_codes_generated_for_every_user_and_me_is_stable(api):
    client, db, referrer, referred, stranger = api
    codes = [code_for(db, user).referral_code for user in [referrer, referred, stranger]]
    assert len(set(codes)) == 3
    assert all(len(code) == 10 and code.isalnum() and code == code.upper() for code in codes)
    first = client.get("/referrals/me", headers=headers(referrer))
    second = client.get("/referrals/me", headers=headers(referrer))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json()
    assert first.json()["data"]["referral_code"] == codes[0]
    assert codes[0] in first.json()["data"]["referral_link"]
    assert referrer.referral_claim_expires_at is None


@pytest.mark.parametrize("scenario", ["active", "missing", "inactive_code", "inactive_owner", "self"])
def test_validate_code_without_side_effects(api, scenario):
    client, db, referrer, referred, _ = api

    code = code_for(db, referrer)
    value = code.referral_code

    if scenario == "missing":
        value = "ZZZZZZZZZZ"

    elif scenario == "inactive_code":
        code.is_active = False

    elif scenario == "inactive_owner":
        referrer.is_active = False

    elif scenario == "self":
        value = code_for(db, referred).referral_code

    db.commit()

    count_before = db.scalar(
        select(func.count()).select_from(Referral)
    )

    response = client.post(
        "/referrals/validate",
        json={"referral_code": value.lower()},
        headers=headers(referred),
    )

    assert response.status_code == 200

    assert response.json()["data"]["valid"] is (
        scenario == "active"
    )

    count_after = db.scalar(
        select(func.count()).select_from(Referral)
    )

    assert count_after == count_before

def test_claim_persists_one_attribution_without_reward(api):
    _, db, referrer, referred, _ = api

    referral = claim(api)

    assert (
        referral.referrer_user_id,
        referral.referred_user_id,
        referral.status,
    ) == (
        referrer.id,
        referred.id,
        "registered",
    )

    assert referral.referral_code == code_for(
        db, referrer
    ).referral_code

    assert referred.referral_claim_expires_at is None

    assert db.scalar(
        select(func.count())
        .select_from(ReferralReward)
        .where(
            ReferralReward.referral_id == referral.id
        )
    ) == 0

    assert db.scalar(
        select(func.count())
        .select_from(WalletTransaction)
        .where(
            WalletTransaction.user_id.in_(
                [referrer.id, referred.id]
            )
        )
    ) == 0

    assert db.scalar(
        select(Wallet.balance_coins)
        .where(Wallet.user_id == referred.id)
    ) == 0

@pytest.mark.parametrize(("scenario", "status"), [("self", 422), ("missing", 404), ("inactive_code", 404),
                                                   ("inactive_owner", 404), ("existing", 403), ("expired", 403), ("duplicate", 409)])
def test_reject_invalid_claims(api, scenario, status):
    client, db, referrer, referred, stranger = api
    value = code_for(db, referrer).referral_code
    if scenario == "self":
        value = code_for(db, referred).referral_code
    elif scenario == "missing":
        value = "ZZZZZZZZZZ"
    elif scenario == "inactive_code":
        code_for(db, referrer).is_active = False
    elif scenario == "inactive_owner":
        referrer.is_active = False
    elif scenario == "existing":
        referred = stranger
    elif scenario == "expired":
        referred.referral_claim_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    elif scenario == "duplicate":
        claim(api)
    db.commit()
    response = client.post("/referrals/claim", json={"referral_code": value}, headers=headers(referred))
    assert response.status_code == status, response.text


@pytest.mark.parametrize("path", ["/referrals/me", "/referrals/me/stats", "/referrals/history", "/referrals/validate", "/referrals/claim"])
@pytest.mark.parametrize("credential", ["missing", "invalid", "unknown", "inactive", "refresh", "expired"])
def test_all_routes_require_valid_jwt(api, path, credential):
    client, db, referrer, referred, _ = api
    auth = {}
    if credential != "missing":
        token = "invalid"
        if credential == "unknown":
            token = create_access_token(uuid4())
        elif credential == "inactive":
            referred.is_active = False
            db.commit()
            token = create_access_token(referred.id)
        elif credential == "refresh":
            token = create_refresh_token(referred.id)
        elif credential == "expired":
            import jwt
            payload = jwt.decode(create_access_token(referred.id), options={"verify_signature": False})
            payload["iat"] = int((datetime.now(timezone.utc) - timedelta(hours=2)).timestamp())
            payload["exp"] = int((datetime.now(timezone.utc) - timedelta(hours=1)).timestamp())
            token = jwt.encode(payload, JWT_SECRET_KEY, algorithm=JWT_ALGORITHM)
        auth = {"Authorization": f"Bearer {token}"}
    response = (client.post(path, json={"referral_code": code_for(db, referrer).referral_code}, headers=auth)
                if path.endswith(("validate", "claim")) else client.get(path, headers=auth))
    assert response.status_code == (403 if credential == "inactive" else 401)


def test_reward_credits_both_wallets_once_and_links_history(api):
    client, db, referrer, referred, stranger = api
    referral = claim(api)
    call = make_paid_call(db, referred, referral)
    assert referral_service.reward_qualified_call(db, call.id)
    db.commit()
    assert not referral_service.reward_qualified_call(db, call.id)
    db.commit()
    db.expire_all()
    assert db.get(Referral, referral.id).status == "rewarded"
    assert db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == referrer.id)) == settings.REFERRAL_REFERRER_COINS
    assert db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == referred.id)) == 90 + settings.REFERRAL_REFERRED_COINS
    rewards = db.scalars(select(ReferralReward).where(ReferralReward.referral_id == referral.id)).all()
    assert len(rewards) == 2
    for reward in rewards:
        transaction = db.get(WalletTransaction, reward.wallet_transaction_id)
        assert transaction.user_id == reward.user_id
        assert transaction.amount_coins == reward.coins
        assert transaction.transaction_type == "credit"
        assert transaction.idempotency_key == f"referral:{referral.id}:{reward.reward_type}"
        assert "referral bonus" in transaction.description
    stats = client.get("/referrals/me/stats", headers=headers(referrer)).json()["data"]
    assert stats == {"total_referrals": 1, "successful_referrals": 1, "coins_earned": settings.REFERRAL_REFERRER_COINS}
    history = client.get("/referrals/history", headers=headers(referred)).json()["data"]
    assert history["total"] == 1
    assert history["items"][0]["role"] == "referred"
    assert history["items"][0]["wallet_transaction_id"] is not None
    assert client.get("/referrals/history", headers=headers(stranger)).json()["data"]["items"] == []


@pytest.mark.parametrize("scenario", ["short", "unreconciled", "uncharged", "rejected", "inactive", "before_claim"])
def test_nonqualifying_activity_never_credits_rewards(api, scenario):
    _, db, referrer, referred, _ = api
    referral = claim(api)
    call = make_paid_call(db, referred, referral, seconds=59 if scenario == "short" else 65,
                          reconciled=scenario != "unreconciled", charged=scenario != "uncharged")
    if scenario == "rejected":
        referral.status = "rejected"
    elif scenario == "inactive":
        referrer.is_active = False
    elif scenario == "before_claim":
        referral.created_at = call.ended_at
    db.flush()
    assert not referral_service.reward_qualified_call(db, call.id)
    assert db.scalar(
        select(func.count())
        .select_from(ReferralReward)
        .where(ReferralReward.referral_id == referral.id)
    ) == 0


def test_failure_on_second_credit_rolls_back_both_rewards(api, monkeypatch):
    _, db, referrer, referred, _ = api
    referral = claim(api)
    call = make_paid_call(db, referred, referral)
    db.commit()
    original = referral_service.record_locked_wallet_change
    def fail_second(db, wallet, coins, kind, key, **kwargs):
        if key.endswith(":referred"):
            raise RuntimeError("Injected second-credit failure")
        return original(db, wallet, coins, kind, key, **kwargs)
    monkeypatch.setattr(referral_service, "record_locked_wallet_change", fail_second)
    with pytest.raises(RuntimeError, match="second-credit"):
        referral_service.reward_qualified_call(db, call.id)
    db.expire_all()
    assert db.get(Referral, referral.id).status == "registered"
    assert db.scalar(select(func.count()).select_from(ReferralReward).where(ReferralReward.referral_id == referral.id)) == 0
    assert db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == referrer.id)) in (None, 0)
    assert db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == referred.id)) == 90


def test_database_constraints_prevent_duplicate_codes_and_claims(api):
    _, db, referrer, referred, stranger = api
    code = code_for(db, referrer).referral_code
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(ReferralCode(user_id=stranger.id, referral_code=code))
        db.flush()
    referral = claim(api)
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(Referral(referrer_user_id=referrer.id, referred_user_id=referred.id, referral_code=code))
        db.flush()
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(Referral(referrer_user_id=referrer.id, referred_user_id=referrer.id, referral_code=code))
        db.flush()
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(Referral(referrer_user_id=stranger.id, referred_user_id=referrer.id, referral_code=code))
        db.flush()


def test_google_signup_attribution_and_existing_login_rejected(api, monkeypatch):
    client, db, referrer, _, _ = api
    from app.api.routes import auth
    google = {"google_id": uuid4().hex, "email": f"signup-{uuid4().hex}@example.test"}
    monkeypatch.setattr(auth, "verify_google_token", lambda _: google)
    response = client.post("/api/v1/auth/google", json={"id_token": "verified-by-test", "referral_code": code_for(db, referrer).referral_code})
    assert response.status_code == 201, response.text
    user = db.scalar(select(User).where(User.google_id == google["google_id"]))
    assert db.scalar(select(Referral).where(Referral.referred_user_id == user.id)).referrer_user_id == referrer.id
    assert code_for(db, user) is not None
    duplicate_login = client.post("/api/v1/auth/google", json={"id_token": "verified-by-test", "referral_code": code_for(db, referrer).referral_code})
    assert duplicate_login.status_code == 403


def test_invalid_signup_referral_rolls_back_new_account(api, monkeypatch):
    client, db, _, _, _ = api
    from app.api.routes import auth
    google = {"google_id": uuid4().hex, "email": f"bad-signup-{uuid4().hex}@example.test"}
    monkeypatch.setattr(auth, "verify_google_token", lambda _: google)
    response = client.post("/api/v1/auth/google", json={"id_token": "verified-by-test", "referral_code": "ZZZZZZZZZZ"})
    assert response.status_code == 404
    assert db.scalar(select(User.id).where(User.google_id == google["google_id"])) is None


def test_billing_reconciliation_automatically_awards_referral(api):
    _, db, referrer, referred, _ = api
    referral = claim(api)
    call = make_paid_call(db, referred, referral, reconciled=False, charged=False)
    wallet = get_or_create_wallet(db, referred.id)
    record_locked_wallet_change(db, wallet, 100, "credit", uuid4().hex)
    db.commit()
    call_id = call.id
    assert process_next_billing_interval(db, call_id) == "billed"
    assert process_next_billing_interval(db, call_id) == "billed"
    assert db.scalar(
        select(func.count())
        .select_from(ReferralReward)
        .where(ReferralReward.referral_id == referral.id)) == 0
    assert process_next_billing_interval(db, call_id) == "not_due"
    db.expire_all()
    assert db.get(Referral, referral.id).status == "rewarded"
    assert db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == referrer.id)) == settings.REFERRAL_REFERRER_COINS
    assert db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == referred.id)) == 80 + settings.REFERRAL_REFERRED_COINS
    assert process_next_billing_interval(db, call_id) == "not_due"
    assert db.scalar(
        select(func.count())
        .select_from(ReferralReward)
        .where(ReferralReward.referral_id == referral.id)
    ) == 2


def test_history_pagination_and_request_ownership(api):
    client, db, referrer, referred, stranger = api
    claim(api)
    second = new_user(db)
    referral_service.claim_referral(db, second.id, code_for(db, referrer).referral_code)
    db.commit()
    page1 = client.get("/referrals/history?page=1&limit=1", headers=headers(referrer))
    page2 = client.get("/referrals/history?page=2&limit=1", headers=headers(referrer))
    assert page1.status_code == page2.status_code == 200
    assert page1.json()["data"]["total"] == 2
    assert page1.json()["data"]["items"][0]["id"] != page2.json()["data"]["items"][0]["id"]
    assert client.get("/referrals/history?page=0", headers=headers(referrer)).status_code == 422
    assert client.get("/referrals/history?limit=101", headers=headers(referrer)).status_code == 422
    response = client.post("/referrals/claim", headers=headers(stranger), json={
        "referral_code": code_for(db, referrer).referral_code, "user_id": str(referred.id), "coins": 99999,
    })
    assert response.status_code == 422


def test_claim_after_paid_activity_is_rejected(api):
    client, db, referrer, referred, _ = api
    # A newly registered account is still ineligible for retroactive attribution.
    from types import SimpleNamespace
    dummy = SimpleNamespace(created_at=None)
    make_paid_call(db, referred, dummy)
    db.commit()
    response = client.post("/referrals/claim", json={"referral_code": code_for(db, referrer).referral_code}, headers=headers(referred))
    assert response.status_code == 403


def test_database_prevents_duplicate_reward_roles(api):
    _, db, _, referred, _ = api
    referral = claim(api)
    call = make_paid_call(db, referred, referral)
    assert referral_service.reward_qualified_call(db, call.id)
    reward = db.scalar(select(ReferralReward).where(ReferralReward.referral_id == referral.id))
    with pytest.raises(IntegrityError), db.begin_nested():
        db.add(ReferralReward(referral_id=referral.id, user_id=reward.user_id, coins=reward.coins,
                              reward_type=reward.reward_type, status="pending"))
        db.flush()


# Additional database constraint coverage consolidated from BIGNEXT-52.

def unused_referral_code(db):
    while True:
        code = uuid4().hex[:10].upper()
        if db.scalar(select(ReferralCode.id).where(ReferralCode.referral_code == code)) is None:
            return code


def assert_referral_constraint(db, constraint_name, record):
    with pytest.raises(IntegrityError) as exc:
        with db.begin_nested():
            db.add(record)
            db.flush()
    assert exc.value.orig.diag.constraint_name == constraint_name


def test_database_rejects_duplicate_referral_code(api):
    _, db, referrer, _, stranger = api
    stranger_code = code_for(db, stranger)
    with pytest.raises(IntegrityError) as exc:
        with db.begin_nested():
            stranger_code.referral_code = code_for(db, referrer).referral_code
            db.flush()
    assert exc.value.orig.diag.constraint_name == "uq_referral_codes_code"


def test_database_rejects_multiple_codes_per_user(api):
    _, db, referrer, _, _ = api
    assert_referral_constraint(db, "uq_referral_codes_user", ReferralCode(
        user_id=referrer.id, referral_code=unused_referral_code(db),
    ))


@pytest.mark.parametrize("invalid_code", ["ABC123", "ab12345678", "AB123@5678", "AB123 5678"])
def test_database_rejects_invalid_code_format(api, invalid_code):
    _, db, referrer, _, _ = api
    code = code_for(db, referrer)
    with pytest.raises(IntegrityError) as exc:
        with db.begin_nested():
            code.referral_code = invalid_code
            db.flush()
    assert exc.value.orig.diag.constraint_name == "ck_referral_codes_format"


def test_database_rejects_nonexistent_code_owner(api):
    _, db, _, _, _ = api
    with pytest.raises(IntegrityError) as exc:
        with db.begin_nested():
            db.add(ReferralCode(user_id=uuid4(), referral_code=unused_referral_code(db)))
            db.flush()
    assert exc.value.orig.sqlstate == "23503"


def test_database_rejects_invalid_referral_status(api):
    _, db, referrer, referred, _ = api
    assert_referral_constraint(db, "ck_referrals_status", Referral(
        referrer_user_id=referrer.id, referred_user_id=referred.id,
        referral_code=code_for(db, referrer).referral_code, status="invalid",
    ))


def test_database_rejects_nonexistent_referral_code(api):
    _, db, referrer, referred, _ = api
    with pytest.raises(IntegrityError) as exc:
        with db.begin_nested():
            db.add(Referral(referrer_user_id=referrer.id, referred_user_id=referred.id,
                            referral_code=unused_referral_code(db), status="registered"))
            db.flush()
    assert exc.value.orig.sqlstate == "23514"


@pytest.mark.parametrize("coins", [0, -10])
def test_database_rejects_invalid_reward_coins(api, coins):
    _, db, referrer, _, _ = api
    referral = claim(api)
    assert_referral_constraint(db, "ck_referral_rewards_coins_positive", ReferralReward(
        referral_id=referral.id, user_id=referrer.id, coins=coins,
        reward_type="referrer", status="pending",
    ))


def test_database_rejects_invalid_reward_type(api):
    _, db, referrer, _, _ = api
    referral = claim(api)
    assert_referral_constraint(db, "ck_referral_rewards_type", ReferralReward(
        referral_id=referral.id, user_id=referrer.id, coins=100,
        reward_type="invalid", status="pending",
    ))


def test_database_rejects_invalid_reward_status(api):
    _, db, referrer, _, _ = api
    referral = claim(api)
    assert_referral_constraint(db, "ck_referral_rewards_status", ReferralReward(
        referral_id=referral.id, user_id=referrer.id, coins=100,
        reward_type="referrer", status="invalid",
    ))


def test_database_requires_transaction_for_credited_reward(api):
    _, db, referrer, _, _ = api
    referral = claim(api)
    assert_referral_constraint(db, "ck_referral_rewards_credited_transaction", ReferralReward(
        referral_id=referral.id, user_id=referrer.id, coins=100,
        reward_type="referrer", status="credited", wallet_transaction_id=None,
    ))


def test_pending_rewards_excluded_from_statistics(api):
    client, db, referrer, referred, _ = api
    referral = claim(api)
    db.add_all([
        ReferralReward(referral_id=referral.id, user_id=referrer.id, coins=100,
                       reward_type="referrer", status="pending"),
        ReferralReward(referral_id=referral.id, user_id=referred.id, coins=50,
                       reward_type="referred", status="pending"),
    ])
    db.commit()
    response = client.get("/referrals/me/stats", headers=headers(referrer))
    assert response.status_code == 200
    assert response.json()["data"] == {
        "total_referrals": 1, "successful_referrals": 0, "coins_earned": 0,
    }
    response = client.get("/referrals/me/stats", headers=headers(referred))
    assert response.status_code == 200
    assert response.json()["data"]["coins_earned"] == 0


def test_referral_statistics_are_isolated_by_user(api):
    client, db, referrer, referred, stranger = api
    referral = claim(api)
    call = make_paid_call(db, referred, referral)
    assert referral_service.reward_qualified_call(db, call.id)
    db.commit()
    expected = [
        (referrer, {"total_referrals": 1, "successful_referrals": 1,
                    "coins_earned": settings.REFERRAL_REFERRER_COINS}),
        (referred, {"total_referrals": 0, "successful_referrals": 0,
                    "coins_earned": settings.REFERRAL_REFERRED_COINS}),
        (stranger, {"total_referrals": 0, "successful_referrals": 0, "coins_earned": 0}),
    ]
    for user, expected_stats in expected:
        response = client.get("/referrals/me/stats", headers=headers(user))
        assert response.status_code == 200
        assert response.json()["data"] == expected_stats


def test_google_signup_without_referral_creates_account(api, monkeypatch):
    client, db, _, _, _ = api
    from app.api.routes import auth
    google = {"google_id": uuid4().hex, "email": f"signup-{uuid4().hex}@example.test"}
    monkeypatch.setattr(auth, "verify_google_token", lambda _: google)
    response = client.post("/api/v1/auth/google", json={"id_token": "verified-by-test"})
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["success"] is True
    assert body["is_new_user"] is True
    assert body["tokens"]["access_token"]
    assert body["tokens"]["refresh_token"]
    user = db.scalar(select(User).where(User.google_id == google["google_id"]))
    assert user is not None
    assert user.is_active is True
    assert user.referral_claim_expires_at is not None
    assert code_for(db, user) is not None
    assert db.scalar(select(Referral.id).where(Referral.referred_user_id == user.id)) is None
    assert db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == user.id)) == 0


def test_concurrent_claims_and_rewards_are_serialized(pg_engine):
    # Committed setup is necessary to exercise independent PostgreSQL sessions.
    # This test runs last in this module; the disposable database runner removes
    # its committed test data afterwards. Never point this suite at an app DB.
    with Session(pg_engine) as db:
        referrer, referred = new_user(db, eligible=False), new_user(db)
        code = code_for(db, referrer).referral_code
        referrer_id, referred_id = referrer.id, referred.id
        db.commit()
    def attempt_claim(_):
        with Session(pg_engine) as db:
            try:
                result = referral_service.claim_referral(db, referred_id, code)
                referral_id = result.id
                db.commit()
                return 201, referral_id
            except HTTPException as exc:
                db.rollback()
                return exc.status_code, None
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(attempt_claim, range(2)))
    assert sorted(status for status, _ in results) == [201, 409]
    referral_id = next(value for _, value in results if value is not None)
    with Session(pg_engine) as db:
        referral = db.get(Referral, referral_id)
        call = make_paid_call(db, db.get(User, referred_id), referral)
        call_id = call.id
        db.commit()
    def attempt_reward(_):
        with Session(pg_engine) as db:
            result = referral_service.reward_qualified_call(db, call_id)
            db.commit()
            return result
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(attempt_reward, range(2)))
    assert sorted(results) == [False, True]
    with Session(pg_engine) as db:
        assert db.scalar(select(func.count()).select_from(ReferralReward).where(ReferralReward.referral_id == referral_id)) == 2
        assert db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == referrer_id)) == settings.REFERRAL_REFERRER_COINS
        assert db.scalar(select(Wallet.balance_coins).where(Wallet.user_id == referred_id)) == 90 + settings.REFERRAL_REFERRED_COINS


# ============================================================
# Account deletion - referral eligibility
# ============================================================

def set_referral_deletion_state(user, state):
    now = datetime.now(timezone.utc)

    user.is_active = True
    user.is_deletion_requested = True
    user.deleted_at = None
    user.deletion_requested_at = now - timedelta(days=1)
    user.scheduled_deletion_at = now + timedelta(days=29)
    user.deletion_reason = "privacy_concern"

    if state in ("expired", "deleted"):
        user.deletion_requested_at = now - timedelta(days=31)
        user.scheduled_deletion_at = now - timedelta(days=1)

    if state == "deleted":
        user.is_active = False
        user.is_deletion_requested = False
        user.deleted_at = now


@pytest.mark.parametrize(
    "state", ["pending", "expired", "deleted"]
)
def test_account_deletion_owner_code_validation(api, state):
    client, db, referrer, referred, _ = api

    value = code_for(db, referrer).referral_code

    set_referral_deletion_state(referrer, state)
    db.commit()

    response = client.post(
        "/referrals/validate",
        json={"referral_code": value},
        headers=headers(referred),
    )

    assert response.status_code == 200, response.text
    assert response.json()["data"]["valid"] is False

    db.expire_all()

    stored_code = code_for(db, referrer)

    assert stored_code.referral_code == value
    assert stored_code.is_active is True


@pytest.mark.parametrize(
    "state", ["pending", "expired", "deleted"]
)
def test_account_deletion_owner_code_claim(api, state):
    client, db, referrer, referred, _ = api

    value = code_for(db, referrer).referral_code
    original_deadline = referred.referral_claim_expires_at

    set_referral_deletion_state(referrer, state)
    db.commit()

    response = client.post(
        "/referrals/claim",
        json={"referral_code": value},
        headers=headers(referred),
    )

    assert response.status_code == 404, response.text

    db.expire_all()

    assert db.scalar(
        select(Referral.id).where(
            Referral.referred_user_id == referred.id
        )
    ) is None

    assert referred.referral_claim_expires_at == original_deadline


@pytest.mark.parametrize(
    "state", ["pending", "expired", "deleted"]
)
def test_account_deletion_claimant_service_rejected(api, state):
    _, db, referrer, referred, _ = api

    value = code_for(db, referrer).referral_code

    set_referral_deletion_state(referred, state)
    db.commit()

    with pytest.raises(HTTPException) as exc:
        referral_service.claim_referral(
            db, referred.id, value
        )

    assert exc.value.status_code == 403

    db.rollback()

    assert db.scalar(
        select(Referral.id).where(
            Referral.referred_user_id == referred.id
        )
    ) is None


@pytest.mark.parametrize(
    "state", ["pending", "expired", "deleted"]
)
@pytest.mark.parametrize(
    "path",
    [
        "/referrals/me",
        "/referrals/me/stats",
        "/referrals/history",
        "/referrals/validate",
        "/referrals/claim",
    ],
)
def test_account_deletion_referral_routes_blocked(
    api, state, path
):
    client, db, referrer, referred, _ = api

    value = code_for(db, referrer).referral_code
    authorization = headers(referred)

    set_referral_deletion_state(referred, state)
    db.commit()

    if path.endswith(("validate", "claim")):
        response = client.post(
            path,
            json={"referral_code": value},
            headers=authorization,
        )
    else:
        response = client.get(
            path,
            headers=authorization,
        )

    assert response.status_code == 403, response.text


def test_account_deletion_recovered_owner_code_usable(api):
    client, db, referrer, referred, _ = api

    code = code_for(db, referrer)
    original_code = code.referral_code
    original_id = code.id

    set_referral_deletion_state(referrer, "pending")
    db.commit()

    payload = {"referral_code": original_code}

    response = client.post(
        "/referrals/validate",
        json=payload,
        headers=headers(referred),
    )

    assert response.status_code == 200
    assert response.json()["data"]["valid"] is False

    referrer.is_deletion_requested = False
    referrer.deletion_requested_at = None
    referrer.scheduled_deletion_at = None
    referrer.deletion_reason = None
    referrer.deletion_feedback = None

    db.commit()

    response = client.post(
        "/referrals/validate",
        json=payload,
        headers=headers(referred),
    )

    assert response.status_code == 200
    assert response.json()["data"]["valid"] is True

    response = client.post(
        "/referrals/claim",
        json=payload,
        headers=headers(referred),
    )

    assert response.status_code == 201, response.text

    db.expire_all()

    recovered_code = code_for(db, referrer)

    assert recovered_code.id == original_id
    assert recovered_code.referral_code == original_code
    assert recovered_code.is_active is True

    referral = db.scalar(
        select(Referral).where(
            Referral.referred_user_id == referred.id
        )
    )

    assert referral is not None
    assert referral.referrer_user_id == referrer.id
    assert referral.status == "registered"


@pytest.mark.parametrize(
    "state", ["pending", "expired", "deleted"]
)
def test_account_deletion_signup_referral_rejected(
    api, monkeypatch, state
):
    client, db, referrer, _, _ = api

    from app.api.routes import auth

    value = code_for(db, referrer).referral_code

    set_referral_deletion_state(referrer, state)
    db.commit()

    google = {
        "google_id": uuid4().hex,
        "email": f"deletion-signup-{uuid4().hex}@example.test",
    }

    monkeypatch.setattr(
        auth,
        "verify_google_token",
        lambda _: google,
    )

    response = client.post(
        "/api/v1/auth/google",
        json={
            "id_token": "verified-by-test",
            "referral_code": value,
        },
    )

    assert response.status_code == 404, response.text

    assert db.scalar(
        select(User.id).where(
            User.google_id == google["google_id"]
        )
    ) is None

    assert db.scalar(
        select(User.id).where(
            User.email == google["email"]
        )
    ) is None


@pytest.mark.parametrize(
    "participant", ["referrer", "referred"]
)
def test_account_deletion_preserves_credited_rewards(
    api, participant
):
    _, db, referrer, referred, _ = api

    referral = claim(api)

    call = make_paid_call(
        db,
        referred,
        referral,
        seconds=max(
            65,
            settings.REFERRAL_MIN_CALL_SECONDS,
        ),
    )

    assert referral_service.reward_qualified_call(
        db, call.id
    )

    db.commit()

    referral_id = referral.id
    participants = [referrer.id, referred.id]

    balances_before = dict(
        db.execute(
            select(Wallet.user_id, Wallet.balance_coins)
            .where(Wallet.user_id.in_(participants))
        ).all()
    )

    rewards_before = {
        reward.id: (
            reward.user_id,
            reward.coins,
            reward.status,
            reward.wallet_transaction_id,
        )
        for reward in db.scalars(
            select(ReferralReward).where(
                ReferralReward.referral_id == referral_id
            )
        ).all()
    }

    assert len(rewards_before) == 2
    assert all(
        reward[2] == "credited"
        for reward in rewards_before.values()
    )

    target = (
        referrer if participant == "referrer"
        else referred
    )

    set_referral_deletion_state(target, "deleted")

    db.commit()
    db.expire_all()

    assert db.get(
        Referral, referral_id
    ).status == "rewarded"

    balances_after = dict(
        db.execute(
            select(Wallet.user_id, Wallet.balance_coins)
            .where(Wallet.user_id.in_(participants))
        ).all()
    )

    assert balances_after == balances_before

    rewards_after = {
        reward.id: (
            reward.user_id,
            reward.coins,
            reward.status,
            reward.wallet_transaction_id,
        )
        for reward in db.scalars(
            select(ReferralReward).where(
                ReferralReward.referral_id == referral_id
            )
        ).all()
    }

    assert rewards_after == rewards_before

    for reward in rewards_after.values():
        transaction = db.get(
            WalletTransaction, reward[3]
        )

        assert transaction is not None
        assert transaction.user_id == reward[0]
        assert transaction.amount_coins == reward[1]
        assert transaction.transaction_type == "credit"


# ============================================================
# Account deletion - referral transaction concurrency
# ============================================================

from threading import Barrier
from sqlalchemy import text
from sqlalchemy.exc import OperationalError
from app.schemas.account_deletion import AccountDeletionRequest
from app.services import account_deletion_service as deletion_service


@pytest.fixture
def deletion_referral_pair(pg_engine):
    assert pg_engine.url.host in ("localhost", "127.0.0.1")
    assert pg_engine.url.database in {"talkbee_account_deletion_test", "talkbee_account_deletion_regression_test"}

    with Session(pg_engine) as db:
        first = new_user(db)
        second = new_user(db)

        first_id = first.id
        second_id = second.id

        first_code = code_for(db, first).referral_code
        second_code = code_for(db, second).referral_code

        ids = [first_id, second_id]

        identities = {
            first_id: first.email,
            second_id: second.email,
        }

        db.commit()

    try:
        yield (
            pg_engine,
            first_id,
            second_id,
            first_code,
            second_code,
        )

    finally:
        with Session(pg_engine) as db:
            for uid in ids:
                user = db.get(User, uid)
                assert user is not None
                assert user.email == identities[uid]

            # These tests do not create calls or rewards.
            # Remove only referrals between our synthetic users.
            db.execute(
                text(
                    "DELETE FROM referrals "
                    "WHERE referrer_user_id IN (:first, :second) "
                    "AND referred_user_id IN (:first, :second)"
                ),
                {"first": first_id, "second": second_id},
            )

            for uid in ids:
                db.execute(
                    text(
                        "DELETE FROM referral_codes "
                        "WHERE user_id = :uid"
                    ),
                    {"uid": uid},
                )

                transaction_count = db.scalar(
                    text(
                        "SELECT COUNT(*) FROM wallet_transactions "
                        "WHERE user_id = :uid OR wallet_id IN "
                        "(SELECT id FROM wallets WHERE user_id = :uid)"
                    ),
                    {"uid": uid},
                )

                assert transaction_count == 0, (
                    "Unexpected wallet transactions for synthetic user."
                )

                reward_count = db.scalar(
                    text(
                        "SELECT COUNT(*) FROM referral_rewards "
                        "WHERE user_id = :uid"
                    ),
                    {"uid": uid},
                )

                assert reward_count == 0, (
                    "Unexpected referral rewards for synthetic user."
                )

                nonempty_wallets = db.scalar(
                    text(
                        "SELECT COUNT(*) FROM wallets "
                        "WHERE user_id = :uid AND balance_coins <> 0"
                    ),
                    {"uid": uid},
                )

                assert nonempty_wallets == 0, (
                    "Synthetic wallet contains coins."
                )

                db.execute(
                    text(
                        "DELETE FROM wallets "
                        "WHERE user_id = :uid AND balance_coins = 0"
                    ),
                    {"uid": uid},
                )

                db.delete(db.get(User, uid))

            db.commit()


def bound_referral_transaction(db):
    db.execute(text("SET LOCAL lock_timeout = '2s'"))
    db.execute(text("SET LOCAL statement_timeout = '5s'"))


def request_referral_account_deletion(db, uid):
    return deletion_service.request_account_deletion(
        db,
        uid,
        AccountDeletionRequest(reason="privacy_concern", deletion_authorization_token="a" * 43),
        otp_service=Mock(spec_set=["consume_authorization"]),
    )


def assert_referral_lock_conflict(error):
    # PostgreSQL lock_not_available, including lock timeout.
    assert error.value.orig.sqlstate == "55P03"


def attempt_locked_referral_claim(db, uid, code):
    bound_referral_transaction(db)

    with pytest.raises(OperationalError) as error:
        referral_service.claim_referral(db, uid, code)

    assert_referral_lock_conflict(error)
    db.rollback()


def attempt_locked_referral_deletion(db, uid):
    bound_referral_transaction(db)

    with pytest.raises(OperationalError) as error:
        request_referral_account_deletion(db, uid)

    assert_referral_lock_conflict(error)
    db.rollback()


def test_deletion_referral_race_owner_commits(
    deletion_referral_pair,
):
    engine, owner_id, claimant_id, code, _ = (
        deletion_referral_pair
    )

    with Session(engine) as first, Session(engine) as second:
        request_referral_account_deletion(first, owner_id)

        # Claim cannot pass while deletion holds the owner lock.
        attempt_locked_referral_claim(
            second, claimant_id, code
        )

        first.commit()

        with pytest.raises(HTTPException) as error:
            referral_service.claim_referral(
                second, claimant_id, code
            )

        assert error.value.status_code == 404
        second.rollback()

        assert second.scalar(
            select(Referral).where(
                Referral.referred_user_id == claimant_id
            )
        ) is None

        assert second.get(User, owner_id).is_deletion_requested


def test_deletion_referral_race_owner_rolls_back(
    deletion_referral_pair,
):
    engine, owner_id, claimant_id, code, _ = (
        deletion_referral_pair
    )

    with Session(engine) as first, Session(engine) as second:
        request_referral_account_deletion(first, owner_id)

        attempt_locked_referral_claim(
            second, claimant_id, code
        )

        first.rollback()

        result = referral_service.claim_referral(
            second, claimant_id, code
        )

        assert result.referrer_user_id == owner_id
        assert result.referred_user_id == claimant_id

        second.commit()

        assert not second.get(
            User, owner_id
        ).is_deletion_requested


def test_deletion_referral_race_claim_commits_first(
    deletion_referral_pair,
):
    engine, owner_id, claimant_id, code, _ = (
        deletion_referral_pair
    )

    with Session(engine) as first, Session(engine) as second:
        result = referral_service.claim_referral(
            first, claimant_id, code
        )

        referral_id = result.id

        # Deletion cannot pass while claim holds the owner lock.
        attempt_locked_referral_deletion(second, owner_id)

        first.commit()

        request_referral_account_deletion(second, owner_id)
        second.commit()

        stored = second.get(Referral, referral_id)

        assert stored is not None
        assert stored.referrer_user_id == owner_id
        assert stored.referred_user_id == claimant_id
        assert stored.status == "registered"

        assert second.get(User, owner_id).is_deletion_requested


def test_deletion_referral_race_claimant_commits(
    deletion_referral_pair,
):
    engine, owner_id, claimant_id, code, _ = (
        deletion_referral_pair
    )

    with Session(engine) as first, Session(engine) as second:
        request_referral_account_deletion(
            first, claimant_id
        )

        attempt_locked_referral_claim(
            second, claimant_id, code
        )

        first.commit()

        with pytest.raises(HTTPException) as error:
            referral_service.claim_referral(
                second, claimant_id, code
            )

        assert error.value.status_code == 403
        second.rollback()

        assert second.scalar(
            select(Referral).where(
                Referral.referred_user_id == claimant_id
            )
        ) is None


def test_deletion_referral_race_reciprocal_claims(
    deletion_referral_pair,
):
    engine, first_id, second_id, first_code, second_code = (
        deletion_referral_pair
    )

    barrier = Barrier(2, timeout=10)

    def attempt(pair):
        uid, code = pair

        with Session(engine) as db:
            bound_referral_transaction(db)

            barrier.wait()

            result = referral_service.claim_referral(
                db, uid, code
            )

            referral_id = result.id

            db.commit()

            return referral_id

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(
            executor.map(
                attempt,
                [
                    (first_id, second_code),
                    (second_id, first_code),
                ],
            )
        )

    assert len(set(results)) == 2

    with Session(engine) as db:
        first = db.get(Referral, results[0])
        second = db.get(Referral, results[1])

        assert first.referrer_user_id == second_id
        assert first.referred_user_id == first_id

        assert second.referrer_user_id == first_id
        assert second.referred_user_id == second_id


def test_deletion_referral_race_claim_rolls_back(
    deletion_referral_pair,
):
    engine, owner_id, claimant_id, code, _ = (
        deletion_referral_pair
    )

    with Session(engine) as first, Session(engine) as second:
        referral_service.claim_referral(
            first, claimant_id, code
        )

        attempt_locked_referral_deletion(second, owner_id)

        first.rollback()

        request_referral_account_deletion(second, owner_id)
        second.commit()

        assert second.get(User, owner_id).is_deletion_requested

        assert second.scalar(
            select(Referral).where(
                Referral.referred_user_id == claimant_id
            )
        ) is None

        assert second.get(
            User, claimant_id
        ).referral_claim_expires_at is not None
