"""Trusted invoice-input resolver boundary.

The current application stores neither seller tax registration/policy nor
customer billing address/state. This resolver therefore fails closed and
returns ``None`` (the issuance worker's review-required outcome) until an
approved configuration/profile provider is supplied.
"""

from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import CoinPackage, CoinPurchase, User
from app.services.wallet_invoice_finalization_service import FinalizationInputs
from app.workers.wallet_invoice_issuance_worker import InvoiceIdentity


def resolve_trusted_inputs(
    db: Session,
    identity: InvoiceIdentity,
) -> FinalizationInputs | None:
    """Resolve only persisted, authoritative values; never invent tax data."""
    if type(identity) is not InvoiceIdentity:
        raise ValueError("invalid_invoice_identity")
    purchase = db.scalar(select(CoinPurchase).where(
        CoinPurchase.id == identity.purchase_id,
        CoinPurchase.user_id == identity.user_id,
    ))
    user = db.scalar(select(User).where(User.id == identity.user_id))
    package = db.scalar(select(CoinPackage).where(CoinPackage.id == purchase.package_id)) if purchase else None
    if (purchase is None or user is None or package is None
            or purchase.payment_status != "paid"
            or purchase.provider_payment_id is None
            or purchase.paid_at is None):
        return None

    # User has identity email/name only; no authoritative billing address or
    # billing state exists. Seller registration, tax policy and numbering are
    # also intentionally absent from the application data model. Returning
    # None causes the existing worker to preserve the intent as review_required.
    return None


def configured_trusted_resolver(db: Session, identity: InvoiceIdentity) -> FinalizationInputs | None:
    """Worker-compatible entry point for a future approved provider."""
    return resolve_trusted_inputs(db, identity)
