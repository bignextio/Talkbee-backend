"""Transactional wallet operations shared by APIs and billing workers."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import LocalizedHTTPException
from app.models.registration_bonus import BonusGrant
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction

# Types that take coins out of the wallet; every other type adds coins.
OUTGOING_TYPES = {"debit", "promo_expiry"}
TRANSACTION_TYPES = {"debit", "credit", "refund", "purchase", "registration_bonus", "promo_expiry"}
# Promotional credits: the whole amount lands in promo_balance_coins.
PROMO_CREDIT_TYPES = {"registration_bonus"}
PROMO_EXPIRY_DESCRIPTION = "EmoTalker promotional coins expired"


def coin_count(value) -> int:
    """An integer coin amount, or 0 when unset (e.g. a row not yet flushed)."""
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def promo_balance(wallet) -> int:
    """Promotional coins of a wallet."""
    return coin_count(getattr(wallet, "promo_balance_coins", 0))


def get_or_create_wallet(db: Session, user_id: uuid.UUID) -> Wallet:
    """Return the user's wallet, creating an empty one without replacing balances."""
    wallet = db.scalar(select(Wallet).where(Wallet.user_id == user_id))
    if wallet is not None:
        return wallet

    try:
        # The unique user_id constraint makes concurrent first reads safe.
        # A savepoint lets us recover from the losing concurrent insert.
        with db.begin_nested():
            wallet = Wallet(user_id=user_id, balance_coins=0)
            db.add(wallet)
            db.flush()
    except IntegrityError:
        wallet = db.scalar(select(Wallet).where(Wallet.user_id == user_id))
        if wallet is None:
            raise
    return wallet


def validate_coin_amount(amount_coins: int) -> int:
    if (
        isinstance(amount_coins, bool)
        or not isinstance(amount_coins, int)
        or amount_coins <= 0
    ):
        raise ValueError("amount_coins must be a positive integer")

    return amount_coins


def get_wallet_for_update(
    db: Session,
    user_id: uuid.UUID,
) -> Wallet:

    wallet = db.scalar(
        select(Wallet)
        .where(Wallet.user_id == user_id)
        .with_for_update()
    )

    if wallet is None:
        raise LocalizedHTTPException(
            status_code=404,
            message_key="wallet.not_found",
        )

    return wallet


def record_locked_wallet_change(
    db: Session,
    wallet: Wallet,
    amount_coins: int,
    transaction_type: str,
    idempotency_key: str,
    *,
    call_id: uuid.UUID | None = None,
    description: str | None = None,
) -> WalletTransaction:
    """Insert the immutable ledger row and mutate a previously locked wallet.

    Caller must hold the wallet row lock and commit/rollback both writes in
    the same transaction.
    """

    validate_coin_amount(amount_coins)

    if transaction_type not in TRANSACTION_TYPES:
        raise ValueError("Unsupported wallet transaction type")

    if not idempotency_key or len(idempotency_key) > 255:
        raise ValueError("A valid idempotency key is required")

    prior = db.scalar(
        select(WalletTransaction).where(
            WalletTransaction.idempotency_key == idempotency_key
        )
    )

    if prior is not None:
        if (
            prior.wallet_id != wallet.id
            or prior.amount_coins != amount_coins
            or prior.transaction_type != transaction_type
        ):
            raise LocalizedHTTPException(
                status_code=409,
                message_key="wallet.idempotency_conflict",
            )

        return prior

    if transaction_type == "debit":
        # Expired promotional coins must never pay for anything.
        expire_promo_coins_locked(db, wallet)

    before = wallet.balance_coins

    after = (
        before - amount_coins
        if transaction_type in OUTGOING_TYPES
        else before + amount_coins
    )

    if after < 0:
        raise LocalizedHTTPException(
            status_code=400,
            message_key="wallet.insufficient_balance",
        )

    if transaction_type in PROMO_CREDIT_TYPES:
        promo_coins = amount_coins
    elif transaction_type == "promo_expiry":
        if amount_coins > promo_balance(wallet):
            raise RuntimeError("Promotional expiry exceeds the promotional balance")
        promo_coins = amount_coins
    elif transaction_type == "debit":
        # Promotional coins are spent before purchased coins.
        promo_coins = min(promo_balance(wallet), amount_coins)
        _consume_promo_grants(db, wallet, promo_coins)
    else:
        promo_coins = 0

    transaction = WalletTransaction(
        wallet_id=wallet.id,
        user_id=wallet.user_id,
        call_id=call_id,
        transaction_type=transaction_type,
        amount_coins=amount_coins,
        promo_coins=promo_coins,
        balance_before=before,
        balance_after=after,
        description=description,
        idempotency_key=idempotency_key,
    )

    db.add(transaction)
    db.flush()

    wallet.balance_coins = after
    if promo_coins:
        wallet.promo_balance_coins = (
            promo_balance(wallet) - promo_coins
            if transaction_type in OUTGOING_TYPES
            else promo_balance(wallet) + promo_coins
        )

    db.flush()

    return transaction


def _consume_promo_grants(db: Session, wallet: Wallet, coins: int) -> None:
    """Spend ``coins`` from unexpired promotional lots, soonest expiry first."""
    if coins <= 0:
        return
    grants = db.scalars(
        select(BonusGrant)
        .where(BonusGrant.wallet_id == wallet.id, BonusGrant.coins_remaining > 0)
        .order_by(BonusGrant.expires_at, BonusGrant.id)
        .with_for_update()
    ).all()
    left = coins
    for grant in grants:
        used = min(grant.coins_remaining, left)
        grant.coins_remaining -= used
        left -= used
        if left == 0:
            break
    if left:
        raise RuntimeError("Promotional balance does not match its bonus grants")


def expire_promo_coins_locked(
    db: Session,
    wallet: Wallet,
    now: datetime | None = None,
) -> int:
    """Expire overdue promotional lots of a wallet the caller has locked.

    Each lot gets one ``promo_expiry`` ledger row; returns the coins removed.
    """
    if promo_balance(wallet) <= 0:
        return 0
    now = now or datetime.now(timezone.utc)
    due = db.scalars(
        select(BonusGrant)
        .where(
            BonusGrant.wallet_id == wallet.id,
            BonusGrant.coins_remaining > 0,
            BonusGrant.expires_at <= now,
        )
        .order_by(BonusGrant.expires_at, BonusGrant.id)
        .with_for_update()
    ).all()
    total = 0
    for grant in due:
        coins = grant.coins_remaining
        record_locked_wallet_change(
            db, wallet, coins, "promo_expiry", f"promo_expiry:grant:{grant.id}",
            description=PROMO_EXPIRY_DESCRIPTION,
        )
        grant.coins_remaining = 0
        grant.coins_expired += coins
        grant.expired_at = now
        total += coins
    if total:
        db.flush()
    return total


def expire_due_promo_coins(
    db: Session,
    user_id: uuid.UUID,
    now: datetime | None = None,
) -> int:
    """Lock the wallet and expire overdue promotional coins, if it has any.

    Takes no lock when nothing is due. Caller commits.
    """
    now = now or datetime.now(timezone.utc)
    due = db.scalar(
        select(BonusGrant.id)
        .join(Wallet, Wallet.id == BonusGrant.wallet_id)
        .where(
            Wallet.user_id == user_id,
            BonusGrant.coins_remaining > 0,
            BonusGrant.expires_at <= now,
        )
        .limit(1)
    )
    if due is None:
        return 0
    wallet = get_wallet_for_update(db, user_id)
    return expire_promo_coins_locked(db, wallet, now)


def change_wallet_balance(
    db: Session,
    user_id: uuid.UUID,
    amount_coins: int,
    transaction_type: str,
    idempotency_key: str,
    *,
    call_id: uuid.UUID | None = None,
    description: str | None = None,
) -> WalletTransaction:
    """Lock and change a wallet; caller owns the surrounding transaction."""

    wallet = get_wallet_for_update(db, user_id)

    return record_locked_wallet_change(
        db,
        wallet,
        amount_coins,
        transaction_type,
        idempotency_key,
        call_id=call_id,
        description=description,
    )