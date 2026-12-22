"""Bounded, lease-fenced invoice email delivery worker."""

from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4
import signal
import threading

from sqlalchemy import or_, select

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import WalletInvoice, WalletInvoiceDocument, WalletInvoiceEmailDelivery
from app.services.email_service import (
    EmailAttachment, EmailConfigurationError, EmailDisabledError, EmailPermanentDeliveryError,
    EmailService, EmailValidationError,
)
from app.services.wallet_invoice_email_service import EmailPresentationError, render_payment_email
from app.services.wallet_invoice_presentation_service import build_invoice_presentation
from app.services.wallet_invoice_storage_factory import configured_invoice_storage
from app.services.wallet_invoice_storage_service import ArchiveMetadata

LEASE_SECONDS = 300
MAX_BATCH = 8
# Waits before retrying an email that failed before reaching the provider.
RETRY_DELAYS_SECONDS = (60, 300, 900, 3600)
# The connection was never set up, so the request cannot have reached Resend.
UNSENT_NETWORK_CODES = frozenset({"resend_network_connecttimeout", "resend_network_sslerror"})


def claim_batch(limit: int = 1):
    if not settings.WALLET_INVOICE_EMAIL_ENABLED:
        return ()
    if type(limit) is not int or not 1 <= limit <= MAX_BATCH:
        raise ValueError("invalid_email_batch_size")
    now = datetime.now(timezone.utc)
    claims = []
    with SessionLocal() as db, db.begin():
        rows = db.scalars(select(WalletInvoiceEmailDelivery).where(
            or_(WalletInvoiceEmailDelivery.status == "pending",
                (WalletInvoiceEmailDelivery.status == "retry_scheduled")
                & (WalletInvoiceEmailDelivery.next_retry_at <= now)),
        ).order_by(WalletInvoiceEmailDelivery.created_at, WalletInvoiceEmailDelivery.id)
        .with_for_update(skip_locked=True).limit(limit)).all()
        for row in rows:
            row.status = "processing"
            row.lease_token = uuid4()
            row.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
            row.attempt_count += 1
            claims.append((row.id, row.lease_token))
    return tuple(claims)


def process_claim(delivery_id: UUID, lease_token: UUID, *, email_service=None) -> str:
    if not settings.WALLET_INVOICE_EMAIL_ENABLED:
        return "disabled"
    # Until the provider is called nothing can have been sent, so any failure
    # before that point is safe to retry. After it, the outcome is unknown.
    submitting = False
    try:
        with SessionLocal() as db, db.begin():
            delivery = db.scalar(select(WalletInvoiceEmailDelivery).where(
                WalletInvoiceEmailDelivery.id == delivery_id,
                WalletInvoiceEmailDelivery.status == "processing",
                WalletInvoiceEmailDelivery.lease_token == lease_token,
            ).with_for_update())
            if delivery is None:
                return "stale"
            invoice = db.get(WalletInvoice, delivery.invoice_id)
            document = db.scalar(select(WalletInvoiceDocument).where(
                WalletInvoiceDocument.id == delivery.document_id,
                WalletInvoiceDocument.invoice_id == delivery.invoice_id,
                WalletInvoiceDocument.status == "ready",
            ).with_for_update())
            if invoice is None or document is None:
                raise RuntimeError("invoice_archive_unavailable")
            storage = configured_invoice_storage()
            metadata = ArchiveMetadata(document.object_key, document.sha256,
                                       document.size_bytes, document.mime_type)
            content = storage.read_verified(metadata)
            presentation = build_invoice_presentation(invoice)
            rendered = render_payment_email(invoice=presentation, archived_pdf=content,
                                            archived_sha256=metadata.sha256)
            service = email_service or EmailService()
            submitting = True
            provider_id = service.send_email(
                delivery.recipient_email, rendered.subject, rendered.text,
                html_body=rendered.html,
                inline_logo=rendered.logo_png,
                inline_logo_cid=rendered.logo_cid,
                idempotency_key=delivery.idempotency_key,
                attachments=(EmailAttachment(rendered.attachment_filename, content),),
            )
            delivery.status = "accepted"
            delivery.provider_message_id = provider_id
            delivery.accepted_at = datetime.now(timezone.utc)
            delivery.lease_token = None
            delivery.lease_expires_at = None
            delivery.next_retry_at = None
            return "accepted"
    except EmailPermanentDeliveryError as exc:
        _fail(delivery_id, lease_token, getattr(exc, "detail", None) or "email_permanent_failure")
        return "failed"
    except EmailPresentationError:
        _fail(delivery_id, lease_token, "email_presentation_invalid")
        return "failed"
    except EmailValidationError:
        _fail(delivery_id, lease_token, "email_invalid_message")
        return "failed"
    except (EmailDisabledError, EmailConfigurationError) as exc:
        # Raised by configuration checks before any provider call.
        _retry_later(delivery_id, lease_token, _code(exc))
        return "retry_scheduled"
    except Exception as exc:
        if not submitting:
            _retry_later(delivery_id, lease_token, _code(exc))
            return "retry_scheduled"
        code = _code(exc)
        if code in UNSENT_NETWORK_CODES:
            _retry_later(delivery_id, lease_token, code)
            return "retry_scheduled"
        # Network/timeout outcomes are never blindly retried: reconciliation
        # must establish whether the provider accepted the idempotency key.
        _unknown(delivery_id, lease_token, code)
        return "delivery_unknown"


def _code(exc: BaseException) -> str:
    """The provider's safe detail code if it gave one, else the exception name."""
    return (getattr(exc, "detail", None) or type(exc).__name__.lower())[:64]


def _retry_later(delivery_id, token, code):
    with SessionLocal() as db, db.begin():
        row = db.scalar(select(WalletInvoiceEmailDelivery).where(
            WalletInvoiceEmailDelivery.id == delivery_id,
            WalletInvoiceEmailDelivery.lease_token == token,
        ).with_for_update())
        if row:
            delay = RETRY_DELAYS_SECONDS[min(max(row.attempt_count, 1), len(RETRY_DELAYS_SECONDS)) - 1]
            row.status = "retry_scheduled"
            row.failure_code = code
            row.lease_token = None
            row.lease_expires_at = None
            row.next_retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)


def _unknown(delivery_id, token, code):
    with SessionLocal() as db, db.begin():
        row = db.scalar(select(WalletInvoiceEmailDelivery).where(
            WalletInvoiceEmailDelivery.id == delivery_id,
            WalletInvoiceEmailDelivery.lease_token == token,
        ).with_for_update())
        if row:
            row.status = "delivery_unknown"
            row.failure_code = code
            row.lease_token = None
            row.lease_expires_at = None
            row.next_retry_at = None


def _fail(delivery_id, token, code):
    with SessionLocal() as db, db.begin():
        row = db.scalar(select(WalletInvoiceEmailDelivery).where(
            WalletInvoiceEmailDelivery.id == delivery_id,
            WalletInvoiceEmailDelivery.lease_token == token,
        ).with_for_update())
        if row:
            row.status = "failed"
            row.failure_code = code
            row.lease_token = None
            row.lease_expires_at = None

def run_once(limit: int = 1) -> tuple[str, ...]:
    return tuple(process_claim(delivery_id, token) for delivery_id, token in claim_batch(limit))

def run_forever(*, poll_seconds: float = 5.0, stop_event: threading.Event | None = None) -> None:
    if poll_seconds <= 0:
        raise ValueError("invalid_email_poll_interval")
    stopping = stop_event or threading.Event()
    while not stopping.is_set():
        run_once()
        stopping.wait(poll_seconds)

def main() -> int:
    if not settings.WALLET_INVOICE_EMAIL_ENABLED:
        return 0
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    run_forever(stop_event=stop)
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
