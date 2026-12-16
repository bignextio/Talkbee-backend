"""Server-owned referral attribution and atomic wallet rewards.

Callers own the transaction: commit on success and rollback on failure.
Never expose qualification or coin amounts as client-controlled API inputs.
"""
from datetime import datetime, timezone
from urllib.parse import urlencode
from uuid import UUID

from app.core.exceptions import LocalizedHTTPException
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from app.core.config import settings
from app.core.account_status import (
    is_account_pending_deletion,
    is_account_deleted,
)
from app.models.call import Call
from app.models.referral import Referral, ReferralCode, ReferralReward
from app.models.user import User
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction
from app.services.wallet_service import get_or_create_wallet, record_locked_wallet_change


def get_user_code(db: Session, user_id: UUID) -> ReferralCode:
    # Atomic upsert function also repairs a missing code without races.
    code = db.scalar(select(ReferralCode).where(ReferralCode.user_id == user_id))
    if code is None:
        db.execute(text("SELECT fn_ensure_referral_code(:owner_id)"), {"owner_id": user_id})
        code = db.scalar(select(ReferralCode).where(ReferralCode.user_id == user_id))
    return code


def referral_link(code: str) -> str:
    separator = "&" if "?" in settings.REFERRAL_LINK_BASE_URL else "?"
    return settings.REFERRAL_LINK_BASE_URL + separator + urlencode({"referral_code": code})


def active_code(db: Session, code: str) -> ReferralCode | None:
    return db.scalar(select(ReferralCode).join(User, User.id == ReferralCode.user_id).where(
        ReferralCode.referral_code == code,
        ReferralCode.is_active.is_(True),
        User.is_active.is_(True),
        User.is_deletion_requested.is_(False),
        User.deleted_at.is_(None),
    ))


def claim_referral(
    db: Session,
    user_id: UUID,
    code: str,
) -> Referral:
    # Identify the code owner before acquiring participant locks.
    owner_id = db.scalar(
        select(ReferralCode.user_id).where(
            ReferralCode.referral_code == code
        )
    )

    participant_ids = {user_id}

    if owner_id is not None:
        participant_ids.add(owner_id)

    # Lock both participants in deterministic order.
    # Account deletion uses the same user row locks.
    locked_users = {}

    for participant_id in sorted(participant_ids, key=str):
        participant = db.scalar(
            select(User)
            .where(User.id == participant_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        if participant is not None:
            locked_users[participant_id] = participant

    user = locked_users.get(user_id)

    if (
        user is None
        or not user.is_active
        or is_account_pending_deletion(user)
        or is_account_deleted(user)
    ):
        raise LocalizedHTTPException(
            403,
            "referral.claim_active_account_required",
        )

    if db.scalar(
        select(Referral.id).where(
            Referral.referred_user_id == user_id
        )
    ):
        raise LocalizedHTTPException(
            409,
            "referral.claim_already_claimed",
        )

    now = datetime.now(timezone.utc)

    if (
        user.referral_claim_expires_at is None
        or now >= user.referral_claim_expires_at
    ):
        raise LocalizedHTTPException(
            403,
            "referral.claim_window_expired",
        )

    # Recheck code eligibility after acquiring user locks.
    owner = active_code(db, code)

    if (
        owner is None
        or owner.user_id != owner_id
        or owner.user_id not in locked_users
    ):
        raise LocalizedHTTPException(
            404,
            "referral.claim_invalid_code",
        )

    if owner.user_id == user_id:
        raise LocalizedHTTPException(
            422,
            "referral.claim_self_referral",
        )

    # Prevent retroactive referral attribution.
    completed_paid_call = db.scalar(
        select(Call.id)
        .where(
            Call.caller_id == user_id,
            Call.status == "ended",
            Call.coins_charged > 0,
        )
        .limit(1)
    )

    if completed_paid_call is not None:
        raise LocalizedHTTPException(
            403,
            "referral.claim_after_paid_call",
        )

    referral = Referral(
        referrer_user_id=owner.user_id,
        referred_user_id=user_id,
        referral_code=code,
        status="registered",
        created_at=now,
    )

    db.add(referral)
    user.referral_claim_expires_at = None
    db.flush()

    return referral

def reward_qualified_call(db: Session, call_id: UUID) -> bool:
    """Credit both parties once, only after a trusted ended call is reconciled.

    Invoked by billing reconciliation, never by an end-user reward endpoint.
    The referral lock and deterministic wallet lock order handle retries and
    concurrent call workers. All reward rows and both credits share one savepoint.
    """
    call = db.scalar(select(Call).where(Call.id == call_id).with_for_update())
    if (call is None or call.status != "ended" or call.billing_reconciled_at is None
            or call.connected_at is None or call.ended_at is None or call.coins_charged <= 0
            or (call.ended_at - call.connected_at).total_seconds() < settings.REFERRAL_MIN_CALL_SECONDS):
        return False
    referral = db.scalar(select(Referral).where(
        Referral.referred_user_id == call.caller_id,
    ).with_for_update())
    if referral is None or referral.status not in {"registered", "qualified"} or call.connected_at < referral.created_at:
        return False
    paid = db.scalar(select(WalletTransaction.id).where(
        WalletTransaction.call_id == call.id, WalletTransaction.user_id == call.caller_id,
        WalletTransaction.transaction_type == "debit",
    ).limit(1))
    if paid is None:
        return False
    participants = sorted([referral.referrer_user_id, referral.referred_user_id], key=str)
    active_users = db.scalar(select(func.count()).select_from(User).where(User.id.in_(participants), User.is_active.is_(True)))
    if active_users != 2:
        return False
    with db.begin_nested():
        for user_id in participants:
            get_or_create_wallet(db, user_id)
        wallets = {wallet.user_id: wallet for wallet in db.scalars(
            select(Wallet).where(Wallet.user_id.in_(participants)).order_by(Wallet.user_id).with_for_update()
        ).all()}
        referral.status = "qualified"
        referral.qualified_at = referral.qualified_at or datetime.now(timezone.utc)
        for role, user_id, coins in (
            ("referrer", referral.referrer_user_id, settings.REFERRAL_REFERRER_COINS),
            ("referred", referral.referred_user_id, settings.REFERRAL_REFERRED_COINS),
        ):
            transaction = record_locked_wallet_change(
                db, wallets[user_id], coins, "credit", f"referral:{referral.id}:{role}",
                description=f"TalkBee referral bonus ({role})",
            )
            db.add(ReferralReward(referral_id=referral.id, user_id=user_id, coins=coins,
                                  reward_type=role, status="credited", wallet_transaction_id=transaction.id))
        referral.status = "rewarded"
        db.flush()
    return True
