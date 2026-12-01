
"""Referral management services for TalkBee."""

import secrets
import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.referral_code import ReferralCode
from app.models.user import User

from sqlalchemy import func

from app.models.referral import Referral
from app.models.referral_reward import ReferralReward


REFERRAL_CODE_PREFIX = "TB"
REFERRAL_CODE_LENGTH = 7
REFERRAL_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
MAX_GENERATION_ATTEMPTS = 10


class ReferralError(Exception):
    """Base exception for referral operations."""


class ReferralUserNotFoundError(ReferralError):
    """The requested user does not exist."""


class ReferralUserInactiveError(ReferralError):
    """The user is not eligible for referral code generation."""


class ReferralCodeGenerationError(ReferralError):
    """A unique referral code could not be generated."""


def generate_referral_code() -> str:
    """Generate a cryptographically secure random referral code."""

    suffix = "".join(
        secrets.choice(REFERRAL_CODE_ALPHABET)
        for _ in range(REFERRAL_CODE_LENGTH)
    )

    return f"{REFERRAL_CODE_PREFIX}{suffix}"


def get_referral_code(
    db: Session,
    user_id: uuid.UUID,
) -> ReferralCode | None:
    """Retrieve the existing referral code assigned to a user."""

    return db.scalar(
        select(ReferralCode).where(
            ReferralCode.user_id == user_id
        )
    )


def get_or_create_referral_code(
    db: Session,
    user_id: uuid.UUID,
) -> ReferralCode:
    """
    Retrieve or generate a unique referral code for an active user.

    The caller owns the database transaction.
    This function does not commit or roll back the outer transaction.
    """

    user = db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if user is None:
        raise ReferralUserNotFoundError(
            "Referral user does not exist."
        )

    if not user.is_active:
        raise ReferralUserInactiveError(
            "Inactive users cannot generate referral codes."
        )

    existing_code = get_referral_code(db, user_id)

    if existing_code is not None:
        return existing_code

    for _ in range(MAX_GENERATION_ATTEMPTS):
        try:
            with db.begin_nested():
                referral_code = ReferralCode(
                    user_id=user_id,
                    referral_code=generate_referral_code(),
                    is_active=True,
                )

                db.add(referral_code)
                db.flush()

            return referral_code

        except IntegrityError as exc:
            constraint_name = getattr(
                getattr(exc.orig, "diag", None),
                "constraint_name",
                None,
            )

            if constraint_name == "uq_referral_codes_user_id":
                existing_code = get_referral_code(db, user_id)

                if existing_code is not None:
                    return existing_code

                raise

            if constraint_name == "uq_referral_codes_referral_code":
                continue

            raise

    raise ReferralCodeGenerationError(
        "Unable to generate a unique referral code."
    )

# Referral management exceptions


class InvalidReferralCodeError(ReferralError):
    """The referral code is invalid or unavailable."""


class SelfReferralError(ReferralError):
    """Users cannot refer themselves."""


class ReferralAlreadyClaimedError(ReferralError):
    """The user has already been referred."""


class ReferralEligibilityError(ReferralError):
    """The user is not eligible to claim a referral."""


# Referral code validation


def validate_referral_code(
    db: Session,
    referral_code: str,
    *,
    current_user_id: uuid.UUID | None = None,
) -> ReferralCode:
    """Validate a referral code and its owner's eligibility."""

    normalized_code = referral_code.strip().upper()

    code = db.scalar(
        select(ReferralCode)
        .join(
            User,
            User.id == ReferralCode.user_id,
        )
        .where(
            ReferralCode.referral_code == normalized_code,
            ReferralCode.is_active.is_(True),
            User.is_active.is_(True),
        )
        .execution_options(populate_existing=True)
    )

    if code is None:
        raise InvalidReferralCodeError(
            "Invalid or inactive referral code."
        )

    if (
        current_user_id is not None
        and code.user_id == current_user_id
    ):
        raise SelfReferralError(
            "Users cannot claim their own referral code."
        )

    return code


# Existing referral lookup


def get_claimed_referral(
    db: Session,
    user_id: uuid.UUID,
) -> Referral | None:
    """Retrieve the referral already associated with a user."""

    return db.scalar(
        select(Referral).where(
            Referral.referred_user_id == user_id
        )
    )


# Referral statistics


def get_referral_stats(
    db: Session,
    user_id: uuid.UUID,
) -> dict:
    """Return referral statistics for the specified user."""

    total_referrals = db.scalar(
        select(func.count(Referral.id)).where(
            Referral.referrer_user_id == user_id
        )
    ) or 0

    successful_referrals = db.scalar(
        select(func.count(Referral.id)).where(
            Referral.referrer_user_id == user_id,
            Referral.status.in_(
                ["qualified", "rewarded"]
            ),
        )
    ) or 0

    total_coins_earned = db.scalar(
        select(
            func.coalesce(
                func.sum(ReferralReward.coins),
                0,
            )
        ).where(
            ReferralReward.user_id == user_id,
            ReferralReward.reward_type == "referrer",
            ReferralReward.status == "credited",
        )
    ) or 0

    return {
        "total_referrals": total_referrals,
        "successful_referrals": successful_referrals,
        "total_coins_earned": int(total_coins_earned),
    }


# Referral history


def get_referral_history(
    db: Session,
    user_id: uuid.UUID,
    page: int = 1,
    limit: int = 20,
) -> dict:
    """Return paginated referral history for a user."""

    if page < 1:
        raise ValueError("Page must be at least 1.")

    if not 1 <= limit <= 100:
        raise ValueError("Limit must be between 1 and 100.")

    base = select(Referral).where(
        Referral.referrer_user_id == user_id
    )

    total = db.scalar(
        select(func.count()).select_from(
            base.subquery()
        )
    ) or 0

    reward_totals = (
        select(
            ReferralReward.referral_id,
            func.sum(
                ReferralReward.coins
            ).label("reward_coins"),
        )
        .where(
            ReferralReward.user_id == user_id,
            ReferralReward.reward_type == "referrer",
            ReferralReward.status == "credited",
        )
        .group_by(ReferralReward.referral_id)
        .subquery()
    )

    statement = (
        select(
            Referral,
            func.coalesce(
                reward_totals.c.reward_coins,
                0,
            ).label("reward_coins"),
        )
        .outerjoin(
            reward_totals,
            reward_totals.c.referral_id == Referral.id,
        )
        .where(
            Referral.referrer_user_id == user_id
        )
        .order_by(
            Referral.created_at.desc(),
            Referral.id.desc(),
        )
        .offset((page - 1) * limit)
        .limit(limit)
    )

    rows = db.execute(statement).all()

    return {
        "items": [
            {
                "id": referral.id,
                "referred_user_id": (
                    referral.referred_user_id
                ),
                "referral_code": referral.referral_code,
                "status": referral.status,
                "reward_coins": int(reward_coins),
                "created_at": referral.created_at,
                "qualified_at": referral.qualified_at,
            }
            for referral, reward_coins in rows
        ],
        "total": total,
        "page": page,
        "limit": limit,
    }

# Secure referral attribution during registration


def claim_referral(
    db: Session,
    user_id: uuid.UUID,
    referral_code: str,
    *,
    is_new_user: bool,
) -> Referral:
    """
    Associate a newly registered user with a referrer.

    is_new_user must come from the trusted backend
    registration service, never from a client request.

    The caller owns the database transaction.
    """

    if is_new_user is not True:
        raise ReferralEligibilityError(
            "Only newly registered users can claim referrals."
        )

    user = db.scalar(
        select(User)
        .where(User.id == user_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if user is None:
        raise ReferralUserNotFoundError(
            "Referral user does not exist."
        )

    if not user.is_active:
        raise ReferralUserInactiveError(
            "Inactive users cannot claim referrals."
        )

    existing = get_claimed_referral(db, user_id)

    if existing is not None:
        raise ReferralAlreadyClaimedError(
            "This user has already claimed a referral."
        )

    code = validate_referral_code(
        db,
        referral_code,
        current_user_id=user_id,
    )

    try:
        with db.begin_nested():
            referral = Referral(
                referrer_user_id=code.user_id,
                referred_user_id=user_id,
                referral_code=code.referral_code,
                status="registered",
            )

            db.add(referral)
            db.flush()

        return referral

    except IntegrityError as exc:
        constraint_name = getattr(
            getattr(exc.orig, "diag", None),
            "constraint_name",
            None,
        )

        if constraint_name == "uq_referrals_referred_user_id":
            raise ReferralAlreadyClaimedError(
                "This user has already claimed a referral."
            ) from exc

        raise
