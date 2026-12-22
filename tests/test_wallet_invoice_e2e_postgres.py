"""Disposable PostgreSQL wallet payment-to-invoice delivery journey."""
from datetime import datetime, timezone
from hashlib import sha256
from email import policy
from email.parser import BytesParser
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.orm import Session

from app.core.config import settings
from app.main import app
from app.core.dependencies import get_current_user, get_db
from app.models import WalletInvoice, WalletInvoiceDocument, WalletInvoiceEmailDelivery
from app.services.wallet_invoice_archive_service import archive_staged_pdf
from app.services.wallet_invoice_email_service import render_payment_email
from app.services.wallet_invoice_finalization_service import finalize_wallet_invoice, Outcome
from app.services.wallet_invoice_intent_service import create_wallet_invoice_intent
from app.services.wallet_invoice_local_storage import LocalInvoiceStorage
from app.services.wallet_invoice_pdf_staging_service import claim_pdf_document, stage_pdf_bytes
from app.services.wallet_invoice_presentation_service import build_invoice_presentation
from app.services.wallet_invoice_render_supervisor import render_invoice_pdf
from app.services.wallet_invoice_storage_service import ArchiveMetadata
from app.services.wallet_service import record_locked_wallet_change
from app.models.wallet import Wallet
from app.models.user import User
from app.workers import wallet_invoice_email_worker
from fastapi.testclient import TestClient
from test_wallet_invoice_finalization import trusted
from test_wallet_invoice_intent_postgres import engine, paid_purchase


@pytest.fixture(autouse=True)
def gates(monkeypatch):
    monkeypatch.setattr(settings, "WALLET_INVOICE_ISSUANCE_ENABLED", True)
    monkeypatch.setattr(settings, "WALLET_INVOICE_RENDER_ENABLED", True)
    monkeypatch.setattr(settings, "WALLET_INVOICE_EMAIL_ENABLED", True)
    monkeypatch.setattr(settings, "WALLET_INVOICE_DOWNLOAD_ENABLED", True)
    monkeypatch.setattr(settings, "WALLET_INVOICE_SYNTHETIC_POLICY_ENABLED", True)


def test_payment_to_invoice_pdf_download_email_e2e(tmp_path, engine):
    storage = LocalInvoiceStorage(tmp_path)
    captured = []
    with Session(engine) as db:
        purchase = paid_purchase(db, provider_order_id="order_" + uuid4().hex,
                                 provider_payment_id="pay_" + uuid4().hex)
        wallet = Wallet(user_id=purchase.user_id, balance_coins=0)
        db.add(wallet)
        db.flush()
        record_locked_wallet_change(db, wallet, purchase.total_coins, "purchase", str(purchase.id))
        invoice = create_wallet_invoice_intent(db, purchase)
        result = finalize_wallet_invoice(db, invoice.id, trusted(invoice))
        assert result.outcome == Outcome.ISSUED
        db.flush()
        document = db.scalar(sa.select(WalletInvoiceDocument).where(WalletInvoiceDocument.invoice_id == invoice.id))
        claim = claim_pdf_document(db, document.id)
        presentation = build_invoice_presentation(invoice)
        rendered = render_invoice_pdf(presentation)
        stage_pdf_bytes(db, claim, rendered.content, template_version="v1",
                        renderer_version="e2e", generated_at=datetime.now(timezone.utc))
        archive = archive_staged_pdf(db, document.id, storage)
        assert storage.read_verified(archive) == rendered.content
        assert sha256(rendered.content).hexdigest() == archive.sha256
        assert db.scalar(sa.select(sa.func.count()).select_from(sa.text("wallet_invoice_pdf_staging"))) == 0
        delivery = db.scalar(sa.select(WalletInvoiceEmailDelivery).where(
            WalletInvoiceEmailDelivery.invoice_id == invoice.id))
        assert delivery is not None and delivery.status == "pending"
        content = storage.read_verified(ArchiveMetadata(document.object_key, document.sha256,
                                                        document.size_bytes, document.mime_type))
        email = render_payment_email(presentation, archived_pdf=content, archived_sha256=document.sha256)
        assert email.attachment_sha256 == document.sha256
        expected_filename = email.attachment_filename
        assert email.logo_png.startswith(b"\x89PNG")
        settings.WALLET_INVOICE_STORAGE_PROVIDER = "local"
        settings.WALLET_INVOICE_STORAGE_ROOT = str(tmp_path)
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[get_current_user] = lambda: db.get(User, purchase.user_id)
        try:
            response = TestClient(app).get(f"/api/v1/invoices/{invoice.id}/download")
        finally:
            app.dependency_overrides.clear()
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("application/pdf")
        assert response.headers["content-disposition"].endswith(f'{expected_filename}"')
        assert response.content == rendered.content
        db.commit()

        class CaptureService:
            config = settings

            def send_email(self, *args, **kwargs):
                captured.append((args, kwargs))
                return "capture-message-1"

        real_email_service = wallet_invoice_email_worker.EmailService
        wallet_invoice_email_worker.EmailService = lambda: CaptureService()
        delivery_id, token = wallet_invoice_email_worker.claim_batch(1)[0]
        assert wallet_invoice_email_worker.process_claim(delivery_id, token) == "accepted"
        assert len(captured) == 1
        args, kwargs = captured[0]
        message = real_email_service(settings)._build_message(
            args[0], args[1], args[2], html_body=kwargs["html_body"],
            inline_logo=kwargs["inline_logo"], inline_logo_cid=kwargs["inline_logo_cid"],
            attachments=kwargs["attachments"])
        parsed = BytesParser(policy=policy.default).parsebytes(message.as_bytes())
        logos = [p for p in parsed.walk() if p.get_content_type() == "image/png"]
        pdfs = [p for p in parsed.walk() if p.get_content_type() == "application/pdf"]
        assert len(logos) == 1 and logos[0]["Content-ID"] == "<wallet-logo-v1@emotalker>"
        assert logos[0].get_payload(decode=True) == email.logo_png
        assert len(pdfs) == 1 and sha256(pdfs[0].get_payload(decode=True)).hexdigest() == archive.sha256
        assert pdfs[0].get_filename() == expected_filename
        assert wallet_invoice_email_worker.claim_batch(1) == ()
        assert wallet.balance_coins == purchase.total_coins
        assert finalize_wallet_invoice(db, invoice.id, trusted(invoice)).outcome == Outcome.ALREADY_ISSUED
        assert db.scalar(sa.select(sa.func.count()).select_from(WalletInvoice).where(
            WalletInvoice.purchase_id == purchase.id)) == 1
        assert db.scalar(sa.select(sa.func.count()).select_from(WalletInvoiceEmailDelivery).where(
            WalletInvoiceEmailDelivery.invoice_id == invoice.id)) == 1
