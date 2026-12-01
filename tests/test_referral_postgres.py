
"""Transactional PostgreSQL tests for BIGNEXT-52 referral management."""

import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from app.services.referral_service import generate_referral_code

from app.models import User, ReferralCode, Referral, ReferralReward


@pytest.fixture(scope="module")
def pg_engine():
    url = os.getenv("REFERRAL_TEST_DATABASE_URL")

    if not url:
        pytest.skip("REFERRAL_TEST_DATABASE_URL is not configured")

    engine = create_engine(url)

    try:
        if engine.url.host not in ("localhost", "127.0.0.1", "::1"):
            pytest.fail("Referral tests require a local database")

        if engine.url.database != "talkbee_referral_test":
            pytest.fail("Referral tests require talkbee_referral_test")

        required = {
            "users",
            "referral_codes",
            "referrals",
            "referral_rewards",
            "wallet_transactions",
        }

        if not required.issubset(inspect(engine).get_table_names()):
            pytest.fail("Referral database migrations are missing")

        with engine.connect() as connection:
            revisions = connection.execute(
                text("SELECT version_num FROM alembic_version")
            ).scalars().all()

            if revisions != ["e484dbddd637"]:
                pytest.fail("Unexpected referral database revision")

        yield engine

    finally:
        engine.dispose()


@pytest.fixture
def db(pg_engine):
    with pg_engine.connect() as connection:
        outer = connection.begin()

        session = Session(
            bind=connection,
            join_transaction_mode="create_savepoint",
        )

        try:
            yield session
        finally:
            session.close()
            outer.rollback()


def make_user(db):
    user = User(
        email=f"referral-{uuid4().hex}@example.test"
    )
    db.add(user)
    db.flush()
    return user


def make_code(db, user, **overrides):
    values = {
        "user_id": user.id,
        "referral_code": generate_referral_code(),
        "is_active": True,
    }
    values.update(overrides)

    code = ReferralCode(**values)
    db.add(code)
    db.flush()
    return code


def make_referral(db, code, referred_user, **overrides):
    values = {
        "referrer_user_id": code.user_id,
        "referred_user_id": referred_user.id,
        "referral_code": code.referral_code,
        "status": "registered",
    }
    values.update(overrides)

    referral = Referral(**values)
    db.add(referral)
    db.flush()
    return referral


def make_reward(db, referral, **overrides):
    values = {
        "referral_id": referral.id,
        "user_id": referral.referrer_user_id,
        "coins": 10,
        "reward_type": "referrer",
        "status": "pending",
    }
    values.update(overrides)

    reward = ReferralReward(**values)
    db.add(reward)
    db.flush()
    return reward


def assert_constraint(db, constraint_name, operation):
    with pytest.raises(IntegrityError) as exc:
        with db.begin_nested():
            operation()

    assert exc.value.orig.diag.constraint_name == constraint_name


@pytest.fixture
def referral_data(db):
    referrer = make_user(db)
    referred = make_user(db)
    code = make_code(db, referrer)

    return referrer, referred, code


# Referral code tests


def test_create_valid_referral_code(db):
    user = make_user(db)
    code = make_code(db, user)

    assert code.id is not None
    assert code.user_id == user.id
    assert code.is_active is True
    assert code.created_at is not None


def test_duplicate_referral_code_rejected(db):
    first = make_user(db)
    second = make_user(db)
    code = make_code(db, first)

    assert_constraint(
        db,
        "uq_referral_codes_referral_code",
        lambda: make_code(
            db, second, referral_code=code.referral_code
        ),
    )


def test_multiple_codes_for_same_user_rejected(db):
    user = make_user(db)
    make_code(db, user)

    assert_constraint(
        db,
        "uq_referral_codes_user_id",
        lambda: make_code(db, user),
    )


def test_referral_code_for_nonexistent_user_rejected(db):
    user = make_user(db)

    assert_constraint(
        db,
        "fk_referral_codes_user_id_users",
        lambda: make_code(db, user, user_id=uuid4()),
    )


# Referral tests


def test_create_valid_referral(db, referral_data):
    referrer, referred, code = referral_data
    referral = make_referral(db, code, referred)

    assert referral.id is not None
    assert referral.referrer_user_id == referrer.id
    assert referral.referred_user_id == referred.id
    assert referral.status == "registered"


def test_self_referral_rejected(db, referral_data):
    referrer, _, code = referral_data

    assert_constraint(
        db,
        "ck_referrals_no_self_referral",
        lambda: make_referral(db, code, referrer),
    )


def test_multiple_referral_claims_rejected(db, referral_data):
    _, referred, code = referral_data
    make_referral(db, code, referred)

    another_referrer = make_user(db)
    another_code = make_code(db, another_referrer)

    assert_constraint(
        db,
        "uq_referrals_referred_user_id",
        lambda: make_referral(db, another_code, referred),
    )


def test_invalid_referral_status_rejected(db, referral_data):
    _, referred, code = referral_data

    assert_constraint(
        db,
        "ck_referrals_status",
        lambda: make_referral(
            db, code, referred, status="invalid"
        ),
    )


def test_nonexistent_referral_code_rejected(db, referral_data):
    _, referred, code = referral_data

    assert_constraint(
        db,
        "fk_referrals_referral_code",
        lambda: make_referral(
            db, code, referred, referral_code=uuid4().hex
        ),
    )


@pytest.mark.parametrize("status", ["qualified", "rewarded"])
def test_qualification_timestamp_required(
    db, referral_data, status
):
    _, referred, code = referral_data

    assert_constraint(
        db,
        "ck_referrals_qualification_timestamp",
        lambda: make_referral(
            db,
            code,
            referred,
            status=status,
            qualified_at=None,
        ),
    )


# Referral reward tests


def test_create_valid_reward(db, referral_data):
    _, referred, code = referral_data
    referral = make_referral(db, code, referred)
    reward = make_reward(db, referral)

    assert reward.id is not None
    assert reward.coins == 10
    assert reward.reward_type == "referrer"
    assert reward.status == "pending"
    assert reward.wallet_transaction_id is None


def test_duplicate_reward_rejected(db, referral_data):
    _, referred, code = referral_data
    referral = make_referral(db, code, referred)
    make_reward(db, referral)

    assert_constraint(
        db,
        "uq_referral_rewards_referral_type",
        lambda: make_reward(db, referral),
    )


@pytest.mark.parametrize("coins", [0, -10])
def test_invalid_reward_coins_rejected(
    db, referral_data, coins
):
    _, referred, code = referral_data
    referral = make_referral(db, code, referred)

    assert_constraint(
        db,
        "ck_referral_rewards_coins_positive",
        lambda: make_reward(db, referral, coins=coins),
    )


def test_invalid_reward_type_rejected(db, referral_data):
    _, referred, code = referral_data
    referral = make_referral(db, code, referred)

    assert_constraint(
        db,
        "ck_referral_rewards_type",
        lambda: make_reward(
            db, referral, reward_type="invalid"
        ),
    )


def test_invalid_reward_status_rejected(db, referral_data):
    _, referred, code = referral_data
    referral = make_referral(db, code, referred)

    assert_constraint(
        db,
        "ck_referral_rewards_status",
        lambda: make_reward(
            db, referral, status="invalid"
        ),
    )


def test_credited_reward_requires_transaction(db, referral_data):
    _, referred, code = referral_data
    referral = make_referral(db, code, referred)

    assert_constraint(
        db,
        "ck_referral_rewards_transaction_status",
        lambda: make_reward(
            db,
            referral,
            status="credited",
            wallet_transaction_id=None,
        ),
    )


def test_both_participants_can_receive_rewards(db, referral_data):
    referrer, referred, code = referral_data
    referral = make_referral(db, code, referred)

    first = make_reward(db, referral)

    second = make_reward(
        db,
        referral,
        user_id=referred.id,
        reward_type="referred",
    )

    assert first.id != second.id
    assert first.user_id == referrer.id
    assert second.user_id == referred.id

# Referral code service integration tests


def test_service_creates_referral_code(db):
    from app.services.referral_service import (
        get_or_create_referral_code,
    )

    user = make_user(db)

    result = get_or_create_referral_code(db, user.id)

    assert result.id is not None
    assert result.user_id == user.id
    assert result.referral_code.startswith("TB")
    assert len(result.referral_code) == 9
    assert result.is_active is True

    stored = db.get(ReferralCode, result.id)

    assert stored is not None
    assert stored.referral_code == result.referral_code


def test_service_reuses_existing_code(db):
    from app.services.referral_service import (
        get_or_create_referral_code,
    )

    user = make_user(db)

    first = get_or_create_referral_code(db, user.id)
    second = get_or_create_referral_code(db, user.id)

    assert first.id == second.id
    assert first.referral_code == second.referral_code


def test_service_rejects_nonexistent_user(db):
    from app.services.referral_service import (
        ReferralUserNotFoundError,
        get_or_create_referral_code,
    )

    with pytest.raises(ReferralUserNotFoundError):
        get_or_create_referral_code(db, uuid4())


def test_service_rejects_inactive_user(db):
    from app.services.referral_service import (
        ReferralUserInactiveError,
        get_or_create_referral_code,
    )

    user = make_user(db)
    user.is_active = False
    db.flush()

    with pytest.raises(ReferralUserInactiveError):
        get_or_create_referral_code(db, user.id)


def test_service_preserves_inactive_code(db):
    from app.services.referral_service import (
        get_or_create_referral_code,
    )

    user = make_user(db)
    existing = make_code(db, user, is_active=False)

    result = get_or_create_referral_code(db, user.id)

    assert result.id == existing.id
    assert result.is_active is False


def test_service_retries_after_code_collision(db, monkeypatch):
    from app.services import referral_service

    first_user = make_user(db)
    second_user = make_user(db)

    existing = make_code(
        db,
        first_user,
        referral_code="TBABCDEFG",
    )

    candidates = iter([
        existing.referral_code,
        "TB2345678",
    ])

    monkeypatch.setattr(
        referral_service,
        "generate_referral_code",
        lambda: next(candidates),
    )

    result = referral_service.get_or_create_referral_code(
        db,
        second_user.id,
    )

    assert result.referral_code == "TB2345678"
    assert result.user_id == second_user.id
    assert result.id != existing.id

    # The original record must remain unchanged.
    db.refresh(existing)

    assert existing.referral_code == "TBABCDEFG"
    assert existing.user_id == first_user.id


def test_service_stops_after_maximum_retries(db, monkeypatch):
    from app.services import referral_service

    first_user = make_user(db)
    second_user = make_user(db)

    existing = make_code(
        db,
        first_user,
        referral_code="TBABCDEFG",
    )

    attempts = []

    def duplicate_code():
        attempts.append(1)
        return existing.referral_code

    monkeypatch.setattr(
        referral_service,
        "generate_referral_code",
        duplicate_code,
    )

    with pytest.raises(
        referral_service.ReferralCodeGenerationError
    ):
        referral_service.get_or_create_referral_code(
            db,
            second_user.id,
        )

    assert len(attempts) == (
        referral_service.MAX_GENERATION_ATTEMPTS
    )

    assert referral_service.get_referral_code(
        db,
        second_user.id,
    ) is None

    # Verify the outer transaction is still usable.
    assert db.get(User, second_user.id) is not None

    db.refresh(existing)

    assert existing.referral_code == "TBABCDEFG"

# Referral management service integration tests


def test_validate_active_referral_code(db):
    from app.services.referral_service import (
        validate_referral_code,
    )

    user = make_user(db)

    code = make_code(
        db,
        user,
        referral_code="TBABCDEFG",
    )

    result = validate_referral_code(
        db,
        "TBABCDEFG",
    )

    assert result.id == code.id
    assert result.user_id == user.id


def test_validate_normalized_referral_code(db):
    from app.services.referral_service import (
        validate_referral_code,
    )

    user = make_user(db)

    code = make_code(
        db,
        user,
        referral_code="TBABCDEFG",
    )

    result = validate_referral_code(
        db,
        " tbabcdefg ",
    )

    assert result.id == code.id


def test_validate_nonexistent_referral_code(db):
    from app.services.referral_service import (
        InvalidReferralCodeError,
        validate_referral_code,
    )

    with pytest.raises(InvalidReferralCodeError):
        validate_referral_code(
            db,
            "TB2345678",
        )


def test_validate_inactive_referral_code(db):
    from app.services.referral_service import (
        InvalidReferralCodeError,
        validate_referral_code,
    )

    user = make_user(db)

    code = make_code(
        db,
        user,
        is_active=False,
    )

    with pytest.raises(InvalidReferralCodeError):
        validate_referral_code(
            db,
            code.referral_code,
        )


def test_validate_inactive_referrer(db):
    from app.services.referral_service import (
        InvalidReferralCodeError,
        validate_referral_code,
    )

    user = make_user(db)
    code = make_code(db, user)

    user.is_active = False
    db.flush()

    with pytest.raises(InvalidReferralCodeError):
        validate_referral_code(
            db,
            code.referral_code,
        )


def test_validate_self_referral_rejected(db):
    from app.services.referral_service import (
        SelfReferralError,
        validate_referral_code,
    )

    user = make_user(db)
    code = make_code(db, user)

    with pytest.raises(SelfReferralError):
        validate_referral_code(
            db,
            code.referral_code,
            current_user_id=user.id,
        )


def test_validate_another_users_code(db):
    from app.services.referral_service import (
        validate_referral_code,
    )

    referrer = make_user(db)
    referred = make_user(db)
    code = make_code(db, referrer)

    result = validate_referral_code(
        db,
        code.referral_code,
        current_user_id=referred.id,
    )

    assert result.user_id == referrer.id


def test_get_existing_claimed_referral(db):
    from app.services.referral_service import (
        get_claimed_referral,
    )

    referrer = make_user(db)
    referred = make_user(db)
    code = make_code(db, referrer)

    referral = make_referral(
        db,
        code,
        referred,
    )

    result = get_claimed_referral(
        db,
        referred.id,
    )

    assert result.id == referral.id


def test_get_missing_claimed_referral(db):
    from app.services.referral_service import (
        get_claimed_referral,
    )

    user = make_user(db)

    assert get_claimed_referral(db, user.id) is None


def test_referral_stats_without_referrals(db):
    from app.services.referral_service import (
        get_referral_stats,
    )

    user = make_user(db)

    assert get_referral_stats(db, user.id) == {
        "total_referrals": 0,
        "successful_referrals": 0,
        "total_coins_earned": 0,
    }


def test_referral_stats_with_multiple_statuses(db):
    from datetime import datetime, timezone

    from app.services.referral_service import (
        get_referral_stats,
    )

    referrer = make_user(db)
    code = make_code(db, referrer)

    statuses = [
        "pending",
        "registered",
        "qualified",
        "rewarded",
        "rejected",
    ]

    for status in statuses:
        referred = make_user(db)

        qualified_at = (
            datetime.now(timezone.utc)
            if status in ("qualified", "rewarded")
            else None
        )

        make_referral(
            db,
            code,
            referred,
            status=status,
            qualified_at=qualified_at,
        )

    result = get_referral_stats(db, referrer.id)

    assert result["total_referrals"] == 5
    assert result["successful_referrals"] == 2
    assert result["total_coins_earned"] == 0


def test_referral_stats_excludes_pending_rewards(db):
    from app.services.referral_service import (
        get_referral_stats,
    )

    referrer = make_user(db)
    referred = make_user(db)
    code = make_code(db, referrer)

    referral = make_referral(
        db,
        code,
        referred,
    )

    make_reward(
        db,
        referral,
        coins=10,
        status="pending",
    )

    result = get_referral_stats(db, referrer.id)

    assert result["total_referrals"] == 1
    assert result["total_coins_earned"] == 0


def test_referral_stats_user_isolation(db):
    from app.services.referral_service import (
        get_referral_stats,
    )

    first_user = make_user(db)
    second_user = make_user(db)
    referred = make_user(db)

    code = make_code(db, first_user)
    make_referral(db, code, referred)

    first_result = get_referral_stats(
        db,
        first_user.id,
    )

    second_result = get_referral_stats(
        db,
        second_user.id,
    )

    assert first_result["total_referrals"] == 1
    assert second_result["total_referrals"] == 0


def test_empty_referral_history(db):
    from app.services.referral_service import (
        get_referral_history,
    )

    user = make_user(db)

    result = get_referral_history(db, user.id)

    assert result == {
        "items": [],
        "total": 0,
        "page": 1,
        "limit": 20,
    }


def test_referral_history_returns_records(db):
    from app.services.referral_service import (
        get_referral_history,
    )

    referrer = make_user(db)
    referred = make_user(db)
    code = make_code(db, referrer)

    referral = make_referral(
        db,
        code,
        referred,
    )

    result = get_referral_history(
        db,
        referrer.id,
    )

    assert result["total"] == 1
    assert len(result["items"]) == 1

    item = result["items"][0]

    assert item["id"] == referral.id
    assert item["referred_user_id"] == referred.id
    assert item["status"] == "registered"
    assert item["reward_coins"] == 0


def test_referral_history_pagination(db):
    from app.services.referral_service import (
        get_referral_history,
    )

    referrer = make_user(db)
    code = make_code(db, referrer)

    for _ in range(5):
        referred = make_user(db)
        make_referral(db, code, referred)

    first = get_referral_history(
        db, referrer.id, page=1, limit=2
    )

    second = get_referral_history(
        db, referrer.id, page=2, limit=2
    )

    third = get_referral_history(
        db, referrer.id, page=3, limit=2
    )

    assert first["total"] == 5
    assert second["total"] == 5
    assert third["total"] == 5

    assert len(first["items"]) == 2
    assert len(second["items"]) == 2
    assert len(third["items"]) == 1

    ids = [
        item["id"]
        for result in (first, second, third)
        for item in result["items"]
    ]

    assert len(set(ids)) == 5


def test_referral_history_user_isolation(db):
    from app.services.referral_service import (
        get_referral_history,
    )

    first_user = make_user(db)
    second_user = make_user(db)
    referred = make_user(db)

    code = make_code(db, first_user)
    make_referral(db, code, referred)

    result = get_referral_history(
        db,
        second_user.id,
    )

    assert result["total"] == 0
    assert result["items"] == []


@pytest.mark.parametrize(
    ("page", "limit"),
    [
        (0, 20),
        (-1, 20),
        (1, 0),
        (1, 101),
    ],
)
def test_referral_history_invalid_pagination(
    db, page, limit
):
    from app.services.referral_service import (
        get_referral_history,
    )

    user = make_user(db)

    with pytest.raises(ValueError):
        get_referral_history(
            db,
            user.id,
            page=page,
            limit=limit,
        )

# Secure referral claim integration tests


def test_new_user_can_claim_referral(db):
    from app.services.referral_service import claim_referral

    referrer = make_user(db)
    referred = make_user(db)
    code = make_code(db, referrer)

    result = claim_referral(
        db,
        referred.id,
        code.referral_code,
        is_new_user=True,
    )

    assert result.id is not None
    assert result.referrer_user_id == referrer.id
    assert result.referred_user_id == referred.id
    assert result.referral_code == code.referral_code
    assert result.status == "registered"
    assert result.qualified_at is None

    stored = db.get(Referral, result.id)

    assert stored is not None
    assert stored.id == result.id


def test_existing_user_cannot_claim_referral(db):
    from app.services.referral_service import (
        ReferralEligibilityError,
        claim_referral,
        get_claimed_referral,
    )

    referrer = make_user(db)
    existing_user = make_user(db)
    code = make_code(db, referrer)

    with pytest.raises(ReferralEligibilityError):
        claim_referral(
            db,
            existing_user.id,
            code.referral_code,
            is_new_user=False,
        )

    assert get_claimed_referral(
        db, existing_user.id
    ) is None


def test_claim_rejects_nonexistent_user(db):
    from app.services.referral_service import (
        ReferralUserNotFoundError,
        claim_referral,
    )

    referrer = make_user(db)
    code = make_code(db, referrer)

    with pytest.raises(ReferralUserNotFoundError):
        claim_referral(
            db,
            uuid4(),
            code.referral_code,
            is_new_user=True,
        )


def test_claim_rejects_inactive_user(db):
    from app.services.referral_service import (
        ReferralUserInactiveError,
        claim_referral,
    )

    referrer = make_user(db)
    referred = make_user(db)
    code = make_code(db, referrer)

    referred.is_active = False
    db.flush()

    with pytest.raises(ReferralUserInactiveError):
        claim_referral(
            db,
            referred.id,
            code.referral_code,
            is_new_user=True,
        )


def test_claim_rejects_self_referral(db):
    from app.services.referral_service import (
        SelfReferralError,
        claim_referral,
    )

    user = make_user(db)
    code = make_code(db, user)

    with pytest.raises(SelfReferralError):
        claim_referral(
            db,
            user.id,
            code.referral_code,
            is_new_user=True,
        )


def test_claim_rejects_invalid_code(db):
    from app.services.referral_service import (
        InvalidReferralCodeError,
        claim_referral,
    )

    user = make_user(db)

    with pytest.raises(InvalidReferralCodeError):
        claim_referral(
            db,
            user.id,
            "TB2345678",
            is_new_user=True,
        )


def test_claim_rejects_inactive_code(db):
    from app.services.referral_service import (
        InvalidReferralCodeError,
        claim_referral,
    )

    referrer = make_user(db)
    referred = make_user(db)

    code = make_code(
        db,
        referrer,
        is_active=False,
    )

    with pytest.raises(InvalidReferralCodeError):
        claim_referral(
            db,
            referred.id,
            code.referral_code,
            is_new_user=True,
        )


def test_claim_rejects_inactive_referrer(db):
    from app.services.referral_service import (
        InvalidReferralCodeError,
        claim_referral,
    )

    referrer = make_user(db)
    referred = make_user(db)
    code = make_code(db, referrer)

    referrer.is_active = False
    db.flush()

    with pytest.raises(InvalidReferralCodeError):
        claim_referral(
            db,
            referred.id,
            code.referral_code,
            is_new_user=True,
        )


def test_claim_rejects_duplicate_referral(db):
    from app.services.referral_service import (
        ReferralAlreadyClaimedError,
        claim_referral,
    )

    referrer = make_user(db)
    referred = make_user(db)
    code = make_code(db, referrer)

    claim_referral(
        db,
        referred.id,
        code.referral_code,
        is_new_user=True,
    )

    with pytest.raises(ReferralAlreadyClaimedError):
        claim_referral(
            db,
            referred.id,
            code.referral_code,
            is_new_user=True,
        )


def test_claim_cannot_change_referrer(db):
    from app.services.referral_service import (
        ReferralAlreadyClaimedError,
        claim_referral,
        get_claimed_referral,
    )

    first_referrer = make_user(db)
    second_referrer = make_user(db)
    referred = make_user(db)

    first_code = make_code(db, first_referrer)
    second_code = make_code(db, second_referrer)

    original = claim_referral(
        db,
        referred.id,
        first_code.referral_code,
        is_new_user=True,
    )

    with pytest.raises(ReferralAlreadyClaimedError):
        claim_referral(
            db,
            referred.id,
            second_code.referral_code,
            is_new_user=True,
        )

    stored = get_claimed_referral(db, referred.id)

    assert stored.id == original.id
    assert stored.referrer_user_id == first_referrer.id


def test_claim_normalizes_referral_code(db):
    from app.services.referral_service import claim_referral

    referrer = make_user(db)
    referred = make_user(db)

    code = make_code(
        db,
        referrer,
        referral_code="TBABCDEFG",
    )

    result = claim_referral(
        db,
        referred.id,
        " tbabcdefg ",
        is_new_user=True,
    )

    assert result.referral_code == code.referral_code


def test_claim_does_not_create_rewards(db):
    from sqlalchemy import func, select

    from app.services.referral_service import claim_referral

    referrer = make_user(db)
    referred = make_user(db)
    code = make_code(db, referrer)

    result = claim_referral(
        db,
        referred.id,
        code.referral_code,
        is_new_user=True,
    )

    reward_count = db.scalar(
        select(func.count(ReferralReward.id)).where(
            ReferralReward.referral_id == result.id
        )
    )

    assert reward_count == 0
    assert result.status == "registered"
    assert result.qualified_at is None


def test_claim_updates_referral_statistics(db):
    from app.services.referral_service import (
        claim_referral,
        get_referral_stats,
    )

    referrer = make_user(db)
    referred = make_user(db)
    code = make_code(db, referrer)

    claim_referral(
        db,
        referred.id,
        code.referral_code,
        is_new_user=True,
    )

    result = get_referral_stats(db, referrer.id)

    assert result["total_referrals"] == 1
    assert result["successful_referrals"] == 0
    assert result["total_coins_earned"] == 0

# --------------------------------------------------
# BIGNEXT-52: Qualification and wallet reward tests
# --------------------------------------------------

from sqlalchemy import func, select

from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction

from app.services.referral_reward_service import (
    ReferralNotFoundError,
    ReferralNotQualifiedError,
    InvalidReferralStatusError,
    ReferralRewardConflictError,
    qualify_referral,
    distribute_referral_rewards,
    get_referral_rewards,
)

from app.services.wallet_service import (
    get_or_create_wallet,
)


def make_reward_test_referral(db):
    referrer = make_user(db)
    referred = make_user(db)

    code = make_code(db, referrer)

    referral = make_referral(
        db,
        code,
        referred,
        status="registered",
    )

    get_or_create_wallet(db, referrer.id)
    get_or_create_wallet(db, referred.id)

    return referral


def get_test_wallet_balance(db, user_id):
    return db.scalar(
        select(Wallet.balance_coins).where(
            Wallet.user_id == user_id
        )
    )


def get_test_reward_transactions(db, referral_id):
    return list(
        db.scalars(
            select(WalletTransaction).where(
                WalletTransaction.idempotency_key.in_(
                    [
                        f"referral:{referral_id}:referrer",
                        f"referral:{referral_id}:referred",
                    ]
                )
            )
        ).all()
    )


# --------------------------------------------------
# Qualification tests
# --------------------------------------------------


def test_qualify_registered_referral(db):
    referral = make_reward_test_referral(db)

    result = qualify_referral(db, referral.id)

    assert result.id == referral.id
    assert result.status == "qualified"
    assert result.qualified_at is not None


def test_repeated_qualification_is_idempotent(db):
    referral = make_reward_test_referral(db)

    first = qualify_referral(db, referral.id)
    original_timestamp = first.qualified_at

    second = qualify_referral(db, referral.id)

    assert second.status == "qualified"
    assert second.qualified_at == original_timestamp


def test_qualify_nonexistent_referral(db):
    with pytest.raises(ReferralNotFoundError):
        qualify_referral(db, uuid4())


@pytest.mark.parametrize(
    "status",
    ["pending", "rejected"],
)
def test_invalid_referral_cannot_be_qualified(
    db,
    status,
):
    referral = make_reward_test_referral(db)

    referral.status = status
    db.flush()

    with pytest.raises(InvalidReferralStatusError):
        qualify_referral(db, referral.id)

    assert referral.status == status
    assert referral.qualified_at is None


def test_qualification_does_not_credit_wallets(db):
    referral = make_reward_test_referral(db)

    qualify_referral(db, referral.id)

    assert get_test_wallet_balance(
        db, referral.referrer_user_id
    ) == 0

    assert get_test_wallet_balance(
        db, referral.referred_user_id
    ) == 0

    assert get_referral_rewards(
        db, referral.id
    ) == []

    assert get_test_reward_transactions(
        db, referral.id
    ) == []


# --------------------------------------------------
# Reward distribution tests
# --------------------------------------------------


def test_unqualified_referral_cannot_receive_rewards(db):
    referral = make_reward_test_referral(db)

    with pytest.raises(ReferralNotQualifiedError):
        distribute_referral_rewards(
            db,
            referral.id,
            referrer_coins=100,
            referred_coins=50,
        )

    assert referral.status == "registered"

    assert get_test_wallet_balance(
        db, referral.referrer_user_id
    ) == 0

    assert get_test_wallet_balance(
        db, referral.referred_user_id
    ) == 0


def test_qualified_referral_credits_both_wallets(db):
    referral = make_reward_test_referral(db)

    qualify_referral(db, referral.id)

    rewards = distribute_referral_rewards(
        db,
        referral.id,
        referrer_coins=100,
        referred_coins=50,
    )

    assert len(rewards) == 2
    assert referral.status == "rewarded"

    assert get_test_wallet_balance(
        db, referral.referrer_user_id
    ) == 100

    assert get_test_wallet_balance(
        db, referral.referred_user_id
    ) == 50


def test_reward_records_match_participants(db):
    referral = make_reward_test_referral(db)

    qualify_referral(db, referral.id)

    rewards = distribute_referral_rewards(
        db,
        referral.id,
        referrer_coins=100,
        referred_coins=50,
    )

    by_type = {
        reward.reward_type: reward
        for reward in rewards
    }

    referrer_reward = by_type["referrer"]
    referred_reward = by_type["referred"]

    assert referrer_reward.user_id == (
        referral.referrer_user_id
    )

    assert referred_reward.user_id == (
        referral.referred_user_id
    )

    assert referrer_reward.coins == 100
    assert referred_reward.coins == 50

    for reward in rewards:
        assert reward.referral_id == referral.id
        assert reward.status == "credited"
        assert reward.wallet_transaction_id is not None


def test_reward_creates_correct_wallet_transactions(db):
    referral = make_reward_test_referral(db)

    qualify_referral(db, referral.id)

    rewards = distribute_referral_rewards(
        db,
        referral.id,
        referrer_coins=100,
        referred_coins=50,
    )

    transactions = get_test_reward_transactions(
        db, referral.id
    )

    assert len(transactions) == 2

    for reward in rewards:
        transaction = db.get(
            WalletTransaction,
            reward.wallet_transaction_id,
        )

        assert transaction is not None
        assert transaction.user_id == reward.user_id
        assert transaction.amount_coins == reward.coins
        assert transaction.transaction_type == "credit"
        assert transaction.balance_before == 0
        assert transaction.balance_after == reward.coins
        assert transaction.call_id is None

        assert transaction.idempotency_key == (
            f"referral:{referral.id}:{reward.reward_type}"
        )

        assert transaction.description == (
            f"TalkBee referral reward - {reward.reward_type}"
        )


def test_duplicate_reward_request_is_idempotent(db):
    referral = make_reward_test_referral(db)

    qualify_referral(db, referral.id)

    first = distribute_referral_rewards(
        db,
        referral.id,
        referrer_coins=100,
        referred_coins=50,
    )

    second = distribute_referral_rewards(
        db,
        referral.id,
        referrer_coins=100,
        referred_coins=50,
    )

    assert [reward.id for reward in first] == [
        reward.id for reward in second
    ]

    assert get_test_wallet_balance(
        db, referral.referrer_user_id
    ) == 100

    assert get_test_wallet_balance(
        db, referral.referred_user_id
    ) == 50

    assert len(
        get_test_reward_transactions(db, referral.id)
    ) == 2

    assert len(
        get_referral_rewards(db, referral.id)
    ) == 2


def test_reward_retry_with_different_amounts_rejected(db):
    referral = make_reward_test_referral(db)

    qualify_referral(db, referral.id)

    distribute_referral_rewards(
        db,
        referral.id,
        referrer_coins=100,
        referred_coins=50,
    )

    with pytest.raises(ReferralRewardConflictError):
        distribute_referral_rewards(
            db,
            referral.id,
            referrer_coins=200,
            referred_coins=50,
        )

    assert get_test_wallet_balance(
        db, referral.referrer_user_id
    ) == 100

    assert get_test_wallet_balance(
        db, referral.referred_user_id
    ) == 50


@pytest.mark.parametrize(
    "referrer_coins, referred_coins",
    [
        (0, 50),
        (-100, 50),
        (100, 0),
        (100, -50),
        (True, 50),
        (100, False),
        (10.5, 50),
        (100, "50"),
    ],
)
def test_invalid_reward_amounts_rejected(
    db,
    referrer_coins,
    referred_coins,
):
    referral = make_reward_test_referral(db)

    qualify_referral(db, referral.id)

    with pytest.raises(ValueError):
        distribute_referral_rewards(
            db,
            referral.id,
            referrer_coins=referrer_coins,
            referred_coins=referred_coins,
        )

    assert referral.status == "qualified"

    assert get_test_wallet_balance(
        db, referral.referrer_user_id
    ) == 0

    assert get_test_wallet_balance(
        db, referral.referred_user_id
    ) == 0

    assert get_referral_rewards(
        db, referral.id
    ) == []


# --------------------------------------------------
# Atomic rollback tests
# --------------------------------------------------


def test_second_reward_failure_rolls_back_both_credits(
    db,
    monkeypatch,
):
    from app.services import referral_reward_service

    referral = make_reward_test_referral(db)

    qualify_referral(db, referral.id)

    original = (
        referral_reward_service.credit_participant_reward
    )

    def fail_second_reward(*args, **kwargs):
        if kwargs["reward_type"] == "referred":
            raise RuntimeError(
                "Simulated second reward failure."
            )

        return original(*args, **kwargs)

    monkeypatch.setattr(
        referral_reward_service,
        "credit_participant_reward",
        fail_second_reward,
    )

    with pytest.raises(RuntimeError):
        distribute_referral_rewards(
            db,
            referral.id,
            referrer_coins=100,
            referred_coins=50,
        )

    db.refresh(referral)

    assert referral.status == "qualified"

    assert get_test_wallet_balance(
        db, referral.referrer_user_id
    ) == 0

    assert get_test_wallet_balance(
        db, referral.referred_user_id
    ) == 0

    assert get_referral_rewards(
        db, referral.id
    ) == []

    assert get_test_reward_transactions(
        db, referral.id
    ) == []


# --------------------------------------------------
# Statistics and history integration
# --------------------------------------------------


def test_credited_rewards_update_referral_statistics(db):
    from app.services.referral_service import (
        get_referral_stats,
    )

    referral = make_reward_test_referral(db)

    qualify_referral(db, referral.id)

    distribute_referral_rewards(
        db,
        referral.id,
        referrer_coins=100,
        referred_coins=50,
    )

    stats = get_referral_stats(
        db,
        referral.referrer_user_id,
    )

    assert stats["total_referrals"] == 1
    assert stats["successful_referrals"] == 1
    assert stats["total_coins_earned"] == 100


def test_credited_rewards_appear_in_referral_history(db):
    from app.services.referral_service import (
        get_referral_history,
    )

    referral = make_reward_test_referral(db)

    qualify_referral(db, referral.id)

    distribute_referral_rewards(
        db,
        referral.id,
        referrer_coins=100,
        referred_coins=50,
    )

    history = get_referral_history(
        db,
        referral.referrer_user_id,
    )

    assert history["total"] == 1

    item = history["items"][0]

    assert item["id"] == referral.id
    assert item["status"] == "rewarded"
    assert item["reward_coins"] == 100
    assert item["qualified_at"] is not None


def test_rewarded_referral_qualification_is_idempotent(db):
    referral = make_reward_test_referral(db)

    qualify_referral(db, referral.id)

    original_timestamp = referral.qualified_at

    distribute_referral_rewards(
        db,
        referral.id,
        referrer_coins=100,
        referred_coins=50,
    )

    result = qualify_referral(db, referral.id)

    assert result.status == "rewarded"
    assert result.qualified_at == original_timestamp

# --------------------------------------------------
# Permanent referral code reuse tests
# --------------------------------------------------


def test_multiple_new_users_can_claim_same_referral_code(db):
    from app.services.referral_service import (
        claim_referral,
        get_referral_stats,
        get_referral_history,
        get_or_create_referral_code,
        validate_referral_code,
    )

    referrer = make_user(db)
    code = make_code(db, referrer)

    original_code = code.referral_code
    original_created_at = code.created_at

    referred_users = [
        make_user(db),
        make_user(db),
        make_user(db),
    ]

    claims = []

    for referred_user in referred_users:
        referral = claim_referral(
            db,
            referred_user.id,
            original_code,
            is_new_user=True,
        )

        assert referral.referrer_user_id == referrer.id
        assert referral.referred_user_id == referred_user.id
        assert referral.referral_code == original_code
        assert referral.status == "registered"

        claims.append(referral)

    # Every user has a separate referral record.
    assert len({claim.id for claim in claims}) == 3

    # The original code remains valid and active.
    db.refresh(code)

    assert code.is_active is True
    assert code.referral_code == original_code

    validate_referral_code(db, original_code)

    # Retrieving the code does not generate a new one.
    existing_code = get_or_create_referral_code(
        db,
        referrer.id,
    )

    assert existing_code.id == code.id
    assert existing_code.referral_code == original_code
    assert existing_code.created_at == original_created_at

    # Verify referral statistics.
    stats = get_referral_stats(db, referrer.id)

    assert stats["total_referrals"] == 3
    assert stats["successful_referrals"] == 0
    assert stats["total_coins_earned"] == 0

    # Verify referral history.
    history = get_referral_history(db, referrer.id)

    assert history["total"] == 3
    assert len(history["items"]) == 3

    assert {
        item["referred_user_id"]
        for item in history["items"]
    } == {
        user.id for user in referred_users
    }
