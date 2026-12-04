"""Referral API, constraints, signup, billing, concurrency and reward atomicity.

Requires CALLS_TEST_DATABASE_URL pointing to a migrated disposable *_test DB.
"""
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
