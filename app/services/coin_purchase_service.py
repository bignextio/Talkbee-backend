"""Settle paid coin purchases into the wallet ledger exactly once."""

from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.coin_purchase import CoinPurchase
from app.services.wallet_service import get_or_create_wallet, record_locked_wallet_change


@dataclass(frozen=True)
class SettledPurchase:
    purchase: CoinPurchase
    coins_credited: int
    balance_coins: int


def purchase_idempotency_key(purchase: CoinPurchase) -> str:
    return f"coin-purchase:{purchase.id}"


def lock_purchase_by_order(db: Session, order_id: str) -> CoinPurchase | None:
    return db.scalar(
        select(CoinPurchase)
        .where(CoinPurchase.provider_order_id == order_id)
        .with_for_update()
    )


def settle_paid_purchase(
    db: Session,
    purchase: CoinPurchase,
    payment_id: str,
) -> SettledPurchase:
    """Mark a locked purchase paid and credit its coins.

    The caller must hold the purchase row lock (``with_for_update``) and owns
    the commit. Repeated calls for the same purchase credit nothing extra:
    the purchase status short-circuits, and the ledger idempotency key
    guards against any race that gets past it.
    """

    wallet = get_or_create_wallet(db, purchase.user_id)
    # Re-read under the row lock so a concurrent call debit can't be lost.
    db.refresh(wallet, with_for_update=True)

    if purchase.payment_status == "paid":
        return SettledPurchase(purchase, purchase.total_coins, wallet.balance_coins)

    if purchase.payment_status != "pending":
        raise ValueError(f"Cannot settle a {purchase.payment_status} purchase")

    record_locked_wallet_change(
        db,
        wallet,
        purchase.total_coins,
        "purchase",
        purchase_idempotency_key(purchase),
        description=f"Coin purchase: {purchase.total_coins} coins",
    )
    purchase.payment_status = "paid"
    purchase.provider_payment_id = payment_id
    purchase.paid_at = datetime.now(timezone.utc)
    db.flush()
    return SettledPurchase(purchase, purchase.total_coins, wallet.balance_coins)
