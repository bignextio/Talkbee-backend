from uuid import UUID
from sqlalchemy import select
from app.core.database import SessionLocal
from app.models import WalletInvoiceEmailDelivery, WalletInvoiceEmailReconciliation

def reconcile_email_delivery(*, invoice_id: UUID, delivery_id: UUID, operator_identity: str,
                             outcome: str, reason: str, evidence: str) -> str:
    if not operator_identity or not reason or not evidence:
        raise ValueError("operator, reason and evidence are required")
    if outcome not in {"confirmed_submission", "confirmed_non_submission", "unresolved"}:
        raise ValueError("invalid reconciliation outcome")
    with SessionLocal() as db, db.begin():
        row = db.scalar(select(WalletInvoiceEmailDelivery).where(
            WalletInvoiceEmailDelivery.id == delivery_id,
            WalletInvoiceEmailDelivery.invoice_id == invoice_id,
        ).with_for_update())
        if row is None or row.status != "delivery_unknown":
            raise ValueError("delivery is not unresolved")
        audit = WalletInvoiceEmailReconciliation(
            delivery_id=delivery_id, invoice_id=invoice_id,
            operator_identity=operator_identity[:255], outcome=outcome,
            reason=reason[:2000], evidence=evidence[:4000],
        )
        db.add(audit)
        db.flush([audit])
        if outcome == "confirmed_non_submission":
            row.status = "pending"
            row.failure_code = None
        elif outcome == "confirmed_submission":
            row.status = "accepted"
        return outcome
