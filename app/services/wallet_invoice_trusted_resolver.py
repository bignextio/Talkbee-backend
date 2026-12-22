"""Trusted invoice inputs: the settled purchase, its buyer, and the business config.

Seller, tax and numbering come from wallet_invoice_business_config. The buyer
is the app user's name and email; no billing address is collected, so the place
of supply is the seller's state (see that module). Anything this resolver cannot
vouch for returns None, which the issuance worker turns into review_required.
"""

from datetime import datetime, timezone

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.database import SessionLocal
from app.models import CoinPackage, CoinPurchase, User
from app.schemas.wallet_invoice_financial import Buyer
from app.services import wallet_invoice_business_config as business
from app.services.wallet_invoice_finalization_service import FinalizationInputs, IssuerRegistration
from app.services.wallet_invoice_numbering_service import NumberingPolicy
from app.workers.wallet_invoice_issuance_worker import InvoiceIdentity

_MAX_TEXT = 255


def _clean(text: str | None) -> str:
    """One line of printable text, the way the invoice schemas accept it."""
    printable = "".join(ch if ord(ch) >= 32 and ord(ch) != 127 else " " for ch in (text or ""))
    return " ".join(printable.split())[:_MAX_TEXT].strip()


def _buyer(user: User) -> Buyer | None:
    email = (user.email or "").strip()
    try:
        return Buyer(registration="unregistered", name=_clean(user.name) or email, email=email)
    except ValidationError:
        return None


def _description(package: CoinPackage) -> str:
    name = _clean(package.name)
    return f"EmoTalker coins - {name}" if name else "EmoTalker coins"


def resolve_trusted_inputs(
    db: Session,
    identity: InvoiceIdentity,
    *,
    now: datetime | None = None,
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
            or purchase.paid_at is None
            or purchase.currency != "INR"):
        return None
    # A buyer without an address is only allowed below the Rule 46(e) limit.
    if purchase.amount is None or purchase.amount >= business.UNADDRESSED_LIMIT:
        return None
    buyer = _buyer(user)
    if buyer is None:
        return None

    issued_at = now or datetime.now(timezone.utc)
    return FinalizationInputs(
        purchase_id=purchase.id,
        user_id=user.id,
        policy=business.POLICY,
        buyer=buyer,
        place_of_supply=business.KERALA,
        package_description=_description(package),
        numbering=NumberingPolicy(issuer_scope=business.ISSUER_SCOPE, series=business.INVOICE_SERIES),
        registration=IssuerRegistration(business.ISSUER_SCOPE, business.SELLER_GSTIN),
        template_version="v1",
        issued_at=max(issued_at, purchase.paid_at),
    )


def configured_trusted_resolver(db: Session, identity: InvoiceIdentity) -> FinalizationInputs | None:
    """Resolve with a caller's session."""
    return resolve_trusted_inputs(db, identity)


def production_resolver(identity: InvoiceIdentity) -> FinalizationInputs | None:
    """The issuance worker's resolver: a short read-only session of its own."""
    with SessionLocal() as db:
        return resolve_trusted_inputs(db, identity)
