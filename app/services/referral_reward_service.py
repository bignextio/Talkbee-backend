
"""BIGNEXT-52: Transactional referral qualification and rewards."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.referral import Referral
from app.models.referral_reward import ReferralReward
from app.models.wallet import Wallet

from app.services.referral_service import ReferralError

from app.services.wallet_service import (
    get_or_create_wallet,
    get_wallet_for_update,
    record_locked_wallet_change,
    validate_coin_amount,
)


class ReferralNotFoundError(ReferralError):
    """The requested referral does not exist."""


class ReferralNotQualifiedError(ReferralError):
    """The referral has not been qualified."""


class InvalidReferralStatusError(ReferralError):
    """The referral status does not allow this operation."""


class ReferralRewardConflictError(ReferralError):
    """Existing reward records conflict with the requested reward."""


def get_referral_for_update(
    db: Session,
    referral_id: uuid.UUID,
) -> Referral:
    """Retrieve and lock a referral for transactional operations."""

    referral = db.scalar(
        select(Referral)
        .where(Referral.id == referral_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )

    if referral is None:
        raise ReferralNotFoundError(
            "Referral does not exist."
        )

    return referral


def qualify_referral(
    db: Session,
    referral_id: uuid.UUID,
) -> Referral:
    """
    Mark a registered referral as qualified.

    This function must only be called by trusted backend
    logic after verifying the approved qualifying event.

    The caller owns the database transaction.
    """

    referral = get_referral_for_update(
        db,
        referral_id,
    )

    # Repeated qualification requests are safe.
    if referral.status in ("qualified", "rewarded"):
        return referral

    if referral.status != "registered":
        raise InvalidReferralStatusError(
            "Only registered referrals can be qualified."
        )

    referral.status = "qualified"
    referral.qualified_at = datetime.now(timezone.utc)

    db.flush()

    return referral


def get_referral_rewards(
    db: Session,
    referral_id: uuid.UUID,
) -> list[ReferralReward]:
    """Return reward records associated with a referral."""

    return list(
        db.scalars(
            select(ReferralReward)
            .where(
                ReferralReward.referral_id == referral_id
            )
            .order_by(ReferralReward.reward_type)
            .execution_options(populate_existing=True)
        ).all()
    )


def lock_participant_wallets(
    db: Session,
    referral: Referral,
) -> dict[uuid.UUID, Wallet]:
    """
    Lock both participant wallets in a consistent order.

    Consistent ordering reduces the risk of deadlocks
    during concurrent reward operations.
    """

    user_ids = sorted(
        [
            referral.referrer_user_id,
            referral.referred_user_id,
        ],
        key=str,
    )

    wallets = {}

    for user_id in user_ids:
        get_or_create_wallet(
            db,
            user_id,
        )

        wallet = get_wallet_for_update(
            db,
            user_id,
        )

        # Refresh the balance after obtaining the lock.
        db.refresh(wallet)

        wallets[user_id] = wallet

    return wallets


def validate_existing_rewards(
    rewards: list[ReferralReward],
    referral: Referral,
    referrer_coins: int,
    referred_coins: int,
) -> dict[str, ReferralReward]:
    """Verify existing rewards before returning or retrying them."""

    expected = {
        "referrer": (
            referral.referrer_user_id,
            referrer_coins,
        ),
        "referred": (
            referral.referred_user_id,
            referred_coins,
        ),
    }

    result = {}

    for reward in rewards:
        if reward.reward_type not in expected:
            raise ReferralRewardConflictError(
                "Unexpected referral reward type."
            )

        expected_user_id, expected_coins = expected[
            reward.reward_type
        ]

        if (
            reward.user_id != expected_user_id
            or reward.coins != expected_coins
        ):
            raise ReferralRewardConflictError(
                "Existing referral reward details do not match."
            )

        if reward.reward_type in result:
            raise ReferralRewardConflictError(
                "Duplicate referral reward record."
            )

        result[reward.reward_type] = reward

    return result


def credit_participant_reward(
    db: Session,
    referral: Referral,
    wallet: Wallet,
    reward_type: str,
    coins: int,
    existing_reward: ReferralReward | None = None,
) -> ReferralReward:
    """Credit one participant using the existing wallet ledger."""

    validate_coin_amount(coins)

    if reward_type == "referrer":
        expected_user_id = referral.referrer_user_id

    elif reward_type == "referred":
        expected_user_id = referral.referred_user_id

    else:
        raise ReferralRewardConflictError(
            "Invalid referral reward type."
        )

    if wallet.user_id != expected_user_id:
        raise ReferralRewardConflictError(
            "Wallet does not belong to the reward recipient."
        )

    if existing_reward is not None:
        if (
            existing_reward.referral_id != referral.id
            or existing_reward.user_id != expected_user_id
            or existing_reward.reward_type != reward_type
            or existing_reward.coins != coins
        ):
            raise ReferralRewardConflictError(
                "Existing reward details do not match."
            )

    idempotency_key = (
        f"referral:{referral.id}:{reward_type}"
    )

    description = (
        f"TalkBee referral reward - {reward_type}"
    )

    transaction = record_locked_wallet_change(
        db=db,
        wallet=wallet,
        amount_coins=coins,
        transaction_type="credit",
        idempotency_key=idempotency_key,
        description=description,
    )

    if (
        transaction.user_id != expected_user_id
        or transaction.description != description
        or transaction.call_id is not None
    ):
        raise ReferralRewardConflictError(
            "Wallet transaction does not match referral reward."
        )

    if existing_reward is None:
        reward = ReferralReward(
            referral_id=referral.id,
            user_id=expected_user_id,
            coins=coins,
            reward_type=reward_type,
            status="credited",
            wallet_transaction_id=transaction.id,
        )

        db.add(reward)

    else:
        reward = existing_reward

        if (
            reward.wallet_transaction_id is not None
            and reward.wallet_transaction_id != transaction.id
        ):
            raise ReferralRewardConflictError(
                "Reward is linked to a different transaction."
            )

        reward.status = "credited"
        reward.wallet_transaction_id = transaction.id

    db.flush()

    return reward


def distribute_referral_rewards(
    db: Session,
    referral_id: uuid.UUID,
    *,
    referrer_coins: int,
    referred_coins: int,
) -> list[ReferralReward]:
    """
    Credit both participants for a qualified referral.

    Reward amounts must come from trusted backend
    configuration, never directly from a client request.

    Both wallet credits, ledger records, reward records
    and the referral status are updated atomically.

    The caller owns the outer database transaction.
    """

    validate_coin_amount(referrer_coins)
    validate_coin_amount(referred_coins)

    with db.begin_nested():

        referral = get_referral_for_update(
            db,
            referral_id,
        )

        if referral.status not in (
            "qualified",
            "rewarded",
        ):
            raise ReferralNotQualifiedError(
                "Referral must be qualified before rewards."
            )

        existing_rewards = get_referral_rewards(
            db,
            referral.id,
        )

        rewards_by_type = validate_existing_rewards(
            existing_rewards,
            referral,
            referrer_coins,
            referred_coins,
        )

        # Return previously distributed rewards.
        if referral.status == "rewarded":

            if set(rewards_by_type) != {
                "referrer",
                "referred",
            }:
                raise ReferralRewardConflictError(
                    "Rewarded referral has incomplete records."
                )

            for reward in existing_rewards:
                if (
                    reward.status != "credited"
                    or reward.wallet_transaction_id is None
                ):
                    raise ReferralRewardConflictError(
                        "Rewarded referral has invalid reward records."
                    )

            return [
                rewards_by_type["referrer"],
                rewards_by_type["referred"],
            ]

        # A qualified referral should not have partial
        # credited rewards under the atomic reward flow.
        if any(
            reward.status == "credited"
            for reward in existing_rewards
        ):
            raise ReferralRewardConflictError(
                "Qualified referral contains credited rewards."
            )

        wallets = lock_participant_wallets(
            db,
            referral,
        )

        referrer_reward = credit_participant_reward(
            db=db,
            referral=referral,
            wallet=wallets[
                referral.referrer_user_id
            ],
            reward_type="referrer",
            coins=referrer_coins,
            existing_reward=rewards_by_type.get(
                "referrer"
            ),
        )

        referred_reward = credit_participant_reward(
            db=db,
            referral=referral,
            wallet=wallets[
                referral.referred_user_id
            ],
            reward_type="referred",
            coins=referred_coins,
            existing_reward=rewards_by_type.get(
                "referred"
            ),
        )

        referral.status = "rewarded"

        db.flush()

        return [
            referrer_reward,
            referred_reward,
        ]
