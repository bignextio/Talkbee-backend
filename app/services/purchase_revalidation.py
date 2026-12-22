"""Carry loaded purchase terms across provider I/O without retaining ORM state."""

from dataclasses import dataclass, replace
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.coin_purchase import CoinPurchase
from app.services.payment_reconciliation_service import Outcome, PurchaseSnapshot, reconcile
from app.services.razorpay_payment_service import VerifiedPayment


class SettlementConflict(ValueError):
    """Purchase or payment identity cannot be safely settled."""


@dataclass(frozen=True, slots=True)
class PurchaseTerms:
    purchase_id: UUID
    user_id: UUID
    package_id: UUID
    personalized_offer_id: UUID | None
    coin_amount: int
    bonus_coins: int
    offer_bonus_coins: int
    total_coins: int
    payment: PurchaseSnapshot

    @classmethod
    def from_purchase(cls, purchase: CoinPurchase) -> "PurchaseTerms":
        return cls(
            purchase.id, purchase.user_id, purchase.package_id, purchase.personalized_offer_id,
            purchase.coin_amount, purchase.bonus_coins, purchase.offer_bonus_coins,
            purchase.total_coins, PurchaseSnapshot.from_purchase(purchase),
        )

    def check(self, evidence: VerifiedPayment, payment_id: str) -> Outcome:
        outcome = reconcile(self.payment, evidence, expected_payment_id=payment_id)
        if outcome not in (Outcome.CAPTURED, Outcome.ALREADY_SETTLED):
            raise SettlementConflict(outcome.name)
        return outcome


def lock_and_revalidate(
    db: Session, terms: PurchaseTerms, evidence: VerifiedPayment, payment_id: str,
) -> CoinPurchase:
    """Lock purchase before wallet and offer. Caller owns commit and rollback."""
    initial = terms.check(evidence, payment_id)
    purchase = db.scalar(
        select(CoinPurchase)
        .where(CoinPurchase.id == terms.purchase_id, CoinPurchase.user_id == terms.user_id)
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if purchase is None:
        raise SettlementConflict("Missing purchase")
    current = PurchaseTerms.from_purchase(purchase)
    outcome = current.check(evidence, payment_id)
    # A concurrent settlement of this exact payment is an acceptable transition.
    if initial == Outcome.ALREADY_SETTLED and outcome != initial:
        raise SettlementConflict("Settlement state changed")
    expected = terms
    if initial == Outcome.CAPTURED and outcome == Outcome.ALREADY_SETTLED:
        expected = replace(terms, payment=replace(
            terms.payment, payment_status="paid", provider_payment_id=payment_id,
        ))
    if current != expected:
        raise SettlementConflict("Purchase terms changed")
    other = db.scalar(select(CoinPurchase.id).where(
        CoinPurchase.provider_payment_id == payment_id,
        CoinPurchase.id != terms.purchase_id,
    ))
    if other is not None:
        raise SettlementConflict("Payment already assigned")
    # The unique constraint remains authoritative if concurrent writes race this read.
    return purchase
