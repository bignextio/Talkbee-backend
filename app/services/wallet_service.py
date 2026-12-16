"""Transactional wallet operations shared by APIs and billing workers."""

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.exceptions import LocalizedHTTPException
from app.models.wallet import Wallet
from app.models.wallet_transaction import WalletTransaction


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


# Types that take coins out of the wallet; every other type adds coins.
DEBIT_TRANSACTION_TYPES = frozenset({"debit", "forfeit_on_deletion"})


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

    if transaction_type not in {
        "debit",
        "credit",
        "refund",
        "purchase",
        "forfeit_on_deletion",
    }:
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

    before = wallet.balance_coins

    after = (
        before - amount_coins
        if transaction_type in DEBIT_TRANSACTION_TYPES
        else before + amount_coins
    )

    if after < 0:
        raise LocalizedHTTPException(
            status_code=400,
            message_key="wallet.insufficient_balance",
        )

    transaction = WalletTransaction(
        wallet_id=wallet.id,
        user_id=wallet.user_id,
        call_id=call_id,
        transaction_type=transaction_type,
        amount_coins=amount_coins,
        balance_before=before,
        balance_after=after,
        description=description,
        idempotency_key=idempotency_key,
    )

    db.add(transaction)
    db.flush()

    wallet.balance_coins = after

    db.flush()

    return transaction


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