"""The production invoice path: paid purchase -> issued FINZO invoice -> PDF HTML and email.

Runs against a migrated disposable PostgreSQL database (CALLS_TEST_DATABASE_URL).
The worker and the resolver share one outer transaction that is rolled back.
"""

import re
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import CoinPurchase, User, WalletInvoice, WalletInvoiceDocument
from app.services import wallet_invoice_business_config as business
from app.services import wallet_invoice_trusted_resolver as resolver
from app.services.wallet_invoice_intent_service import create_wallet_invoice_intent
from app.services.wallet_invoice_pdf_service import _render_html, attachment_filename
from app.services.wallet_invoice_presentation_service import build_invoice_presentation
from app.workers import wallet_invoice_issuance_worker as issuance
from app.workers import wallet_invoice_workers as workers
from test_wallet_invoice_intent_postgres import engine, paid_purchase  # noqa: F401

NUMBER = re.compile(r"EMT/\d\d-\d\d/\d{4,}")


@pytest.fixture
def db(engine, monkeypatch):  # noqa: F811
    for flag in ("ISSUANCE", "RENDER", "EMAIL"):
        monkeypatch.setattr(settings, f"WALLET_INVOICE_{flag}_ENABLED", True)
    with engine.connect() as connection:
        outer = connection.begin()

        def factory():
            return Session(bind=connection, join_transaction_mode="create_savepoint")

        monkeypatch.setattr(issuance, "SessionLocal", factory)
        monkeypatch.setattr(resolver, "SessionLocal", factory)
        session = factory()
        try:
            yield session
        finally:
            session.close()
            outer.rollback()


def _queue(db, **changes):
    purchase = paid_purchase(db, **changes)
    # The shared helper uses @example.test, which email validation rightly rejects.
    db.get(User, purchase.user_id).email = f"{uuid4().hex}@example.com"
    db.flush()
    invoice = create_wallet_invoice_intent(db, purchase)
    db.commit()
    return purchase, invoice


def _issue(db, invoice_id):
    results = workers.STAGES["issue"][1]()
    db.expire_all()
    assert any(r.event_id for r in results)
    return db.get(WalletInvoice, invoice_id)


def test_paid_purchase_becomes_a_finzo_tax_invoice(db):
    purchase, intent = _queue(db, amount=Decimal("49.25"))
    db.get(User, purchase.user_id).name = "Asha\tNair "
    db.commit()

    invoice = _issue(db, intent.id)

    assert invoice.status == "issued"
    assert NUMBER.fullmatch(invoice.invoice_number)
    assert invoice.financial_policy_version == "finzo.gst18.v1"
    assert invoice.seller_snapshot["legal_name"] == "FINZO SERVICE PRIVATE LIMITED"
    assert invoice.seller_snapshot["gstin"] == "32AAGCF6888G1ZC"
    assert invoice.place_of_supply_snapshot == {"name": "Kerala", "code": "32"}
    # 18% inside Rs 49.25: tax 7.51, split CGST 3.76 / SGST 3.75.
    assert (invoice.taxable_amount, invoice.total_tax, invoice.total_amount) == (
        Decimal("41.74"), Decimal("7.51"), Decimal("49.25"))
    assert [(c["name"], c["rate"], c["amount"]) for c in invoice.tax_components] == [
        ("CGST", "9.000000", "3.76"), ("SGST", "9.000000", "3.75")]
    assert invoice.line_items[0]["sac"] == "998439"
    assert invoice.line_items[0]["package_description"].startswith("EmoTalker coins")
    assert invoice.buyer_snapshot["name"] == "Asha Nair"
    assert invoice.buyer_snapshot["billing_address"] is None
    document = db.scalar(sa.select(WalletInvoiceDocument).where(WalletInvoiceDocument.invoice_id == invoice.id))
    assert document.status == "pending"  # the render stage picks it up next

    presentation = build_invoice_presentation(invoice)
    html = _render_html(presentation)
    for text in ("FINZO SERVICE PRIVATE LIMITED", "32AAGCF6888G1ZC", "Perumbavoor", "998439",
                 invoice.invoice_number, "Asha Nair", "CGST", "SGST", "Kerala"):
        assert text in html
    assert "None" not in html


def test_the_invoice_email_carries_the_pdf(db):
    pytest.importorskip("PIL")
    from app.services.wallet_invoice_email_service import render_payment_email

    _, intent = _queue(db)
    presentation = build_invoice_presentation(_issue(db, intent.id))
    pdf = b"%PDF-1.7\n1 0 obj\n<<>>\nendobj\n%%EOF"
    email = render_payment_email(presentation, archived_pdf=pdf, archived_sha256=sha256(pdf).hexdigest())

    assert email.attachment_filename == attachment_filename(presentation.invoice_number)
    assert presentation.invoice_number in email.text
    assert "FINZO" in email.html or "EmoTalker" in email.html


def test_numbers_run_in_order(db):
    first = _issue(db, _queue(db)[1].id).invoice_number
    second = _issue(db, _queue(db)[1].id).invoice_number
    assert int(second.rsplit("/", 1)[1]) == int(first.rsplit("/", 1)[1]) + 1


def test_purchases_from_rs_50000_need_review(db):
    _, intent = _queue(db, amount=Decimal("50000.00"))
    assert _issue(db, intent.id).status == "review_required"


def test_resolver_refuses_what_it_cannot_vouch_for(db):
    purchase, intent = _queue(db)
    identity = issuance.InvoiceIdentity(intent.id, purchase.id, purchase.user_id)
    inputs = resolver.resolve_trusted_inputs(db, identity)
    assert inputs.policy is business.POLICY and inputs.buyer.name == db.get(User, purchase.user_id).email

    db.get(CoinPurchase, purchase.id).payment_status = "refunded"
    db.flush()
    assert resolver.resolve_trusted_inputs(db, identity) is None
    stranger = issuance.InvoiceIdentity(intent.id, purchase.id, uuid4())
    assert resolver.resolve_trusted_inputs(db, stranger) is None
