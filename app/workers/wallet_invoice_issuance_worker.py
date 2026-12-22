"""Bounded invoice issue batches. No startup registration or production resolver."""

from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from uuid import UUID
import signal
import threading
import logging
import traceback

from sqlalchemy import func, or_, select, update
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import settings
from app.core.database import SessionLocal
from app.models import OutboxEvent, WalletInvoice
from app.services.wallet_invoice_events import WALLET_INVOICE_ISSUE_EVENT, validate_invoice_event
from app.services.wallet_invoice_finalization_service import (
    AllocationFailure, FinalizationInputs, IntegrityConflict,
    InvalidInvocation, Outcome, PersistenceFailure, StaleIssueClaim, finalize_wallet_invoice,
)


MAX_BATCH = 16
LEASE_SECONDS = 300
MAX_FAILURES = 5
MAX_CLAIMS = 10
_RETRY = "invoice_retry_persistence"
logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class Claim:
    event_id: UUID
    invoice_id: UUID
    attempt: int
    lease_until: datetime
    failures: int


@dataclass(frozen=True, slots=True)
class InvoiceIdentity:
    invoice_id: UUID
    purchase_id: UUID
    user_id: UUID


Resolver = Callable[[InvoiceIdentity], FinalizationInputs | None]


class RetryableResolutionError(RuntimeError):
    """A temporary resolver outage, distinct from missing business information."""


class WorkerUnavailable(RuntimeError):
    """Could not confirm the short claim transaction."""


class Status(str, Enum):
    ISSUED = "issued"
    ALREADY_ISSUED = "already_issued"
    REVIEW_REQUIRED = "review_required"
    DISABLED = "disabled"
    STALE = "stale"
    RETRY = "retry"
    HELD = "held"
    UNCONFIRMED = "unconfirmed"


@dataclass(frozen=True, slots=True)
class Result:
    event_id: UUID
    status: Status
    code: str | None = None


class _Disabled(Exception):
    pass


def _enabled():
    if not settings.WALLET_INVOICE_ISSUANCE_ENABLED:
        raise _Disabled()


def _sanitized_traceback(exc: BaseException) -> str:
    """Return traceback frames without exception text, locals, or arguments."""
    return "".join(traceback.format_list(traceback.extract_tb(exc.__traceback__)))


def _log_unexpected_failure(claim: Claim, exc: BaseException) -> None:
    logger.error(
        "Invoice issuance failed unexpectedly",
        extra={
            "invoice_id": str(claim.invoice_id),
            "outbox_event_id": str(claim.event_id),
            "attempt": claim.attempt,
            "error_classification": "invoice_hold_unexpected",
            "exception_type": type(exc).__name__,
            "sanitized_traceback": _sanitized_traceback(exc),
        },
    )


@contextmanager
def _transaction():
    _enabled()
    with SessionLocal() as db, db.begin():
        connection = db.connection()
        if (connection.dialect.name != "postgresql"
                or getattr(connection.connection.driver_connection, "autocommit", False)):
            raise WorkerUnavailable("transactional_postgresql_required")
        yield db
        _enabled()


def _now(db):
    # PostgreSQL now() stays fixed while waiting for locks.
    return db.scalar(select(func.clock_timestamp()))


def claim_batch(limit: int = 1) -> tuple[Claim, ...]:
    """Commit due leases before returning any work to a caller."""
    if not settings.WALLET_INVOICE_ISSUANCE_ENABLED:
        return ()
    if type(limit) is not int or not 1 <= limit <= MAX_BATCH:
        raise ValueError("invalid_invoice_batch_size")
    try:
        with _transaction() as db:
            events = db.scalars(
                select(OutboxEvent).where(
                    OutboxEvent.event_type == WALLET_INVOICE_ISSUE_EVENT,
                    OutboxEvent.published_at.is_(None),
                    OutboxEvent.available_at <= _now(db),
                    OutboxEvent.attempts.between(0, MAX_CLAIMS - 1),
                    OutboxEvent.delivery_failures < MAX_FAILURES,
                    or_(OutboxEvent.last_error.is_(None), OutboxEvent.last_error == _RETRY),
                ).order_by(OutboxEvent.available_at, OutboxEvent.id)
                .limit(limit).with_for_update(skip_locked=True)
            ).all()
            deadline = _now(db) + timedelta(seconds=LEASE_SECONDS)
            claims = []
            for event in events:
                event.attempts += 1
                event.available_at = deadline
                claims.append(Claim(event.id, event.aggregate_id, event.attempts,
                                    deadline, event.delivery_failures))
        return tuple(claims)
    except _Disabled:
        return ()
    except Exception:
        pass
    raise WorkerUnavailable("claim_unconfirmed")


def _owns(db, event, claim):
    return (
        event is not None and event.id == claim.event_id
        and event.aggregate_id == claim.invoice_id and event.event_type == WALLET_INVOICE_ISSUE_EVENT
        and event.published_at is None and event.last_error in (None, _RETRY)
        and event.attempts == claim.attempt and event.delivery_failures == claim.failures
        and event.available_at == claim.lease_until and _now(db) < claim.lease_until
    )


def _resolve(claim, resolver):
    # Only a preflight read. Authoritative identity and lease checks follow under lock.
    with _transaction() as db:
        event = db.get(OutboxEvent, claim.event_id)
        if not _owns(db, event, claim):
            raise StaleIssueClaim()
        try:
            validate_invoice_event(event_type=event.event_type, aggregate_id=event.aggregate_id,
                                   payload=event.payload, deduplication_key=event.deduplication_key)
        except ValueError:
            raise IntegrityConflict("malformed_issue_event") from None
        invoice = db.get(WalletInvoice, claim.invoice_id)
        if invoice is None:
            raise IntegrityConflict("missing_invoice")
        if invoice.status != "pending":
            return None
        identity = InvoiceIdentity(invoice.id, invoice.purchase_id, invoice.user_id)
    _enabled()
    return resolver(identity)


def _acknowledge(db, claim):
    # Finalization still holds this exact row lock. An expired fence aborts all writes.
    result = db.execute(
        update(OutboxEvent).where(
            OutboxEvent.id == claim.event_id,
            OutboxEvent.aggregate_id == claim.invoice_id,
            OutboxEvent.event_type == WALLET_INVOICE_ISSUE_EVENT,
            OutboxEvent.published_at.is_(None),
            OutboxEvent.attempts == claim.attempt,
            OutboxEvent.delivery_failures == claim.failures,
            OutboxEvent.available_at == claim.lease_until,
            OutboxEvent.available_at > func.clock_timestamp(),
        ).values(published_at=func.clock_timestamp(), last_error=None)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        raise StaleIssueClaim()


def _record_failure(claim, code):
    """Fence failure writes in a fresh event-only transaction after rollback."""
    try:
        with _transaction() as db:
            event = db.get(OutboxEvent, claim.event_id, with_for_update=True)
            if not _owns(db, event, claim):
                return Result(claim.event_id, Status.STALE)
            event.delivery_failures += 1
            if code == _RETRY and (event.delivery_failures >= MAX_FAILURES or event.attempts >= MAX_CLAIMS):
                code = "invoice_hold_exhausted"
            event.last_error = code
            if code == _RETRY:
                delay = min(300, 15 * 2 ** (event.delivery_failures - 1))
                event.available_at = _now(db) + timedelta(seconds=delay)
                return Result(claim.event_id, Status.RETRY, code)
            return Result(claim.event_id, Status.HELD, code)
    except _Disabled:
        return Result(claim.event_id, Status.DISABLED)
    except Exception:
        # An uncertain commit or unavailable database must not be reported as success.
        return Result(claim.event_id, Status.UNCONFIRMED, "failure_record_unconfirmed")


def process_claim(claim: Claim, resolver: Resolver) -> Result:
    """Process one committed claim. None from the trusted resolver requests review."""
    if not settings.WALLET_INVOICE_ISSUANCE_ENABLED:
        return Result(claim.event_id, Status.DISABLED)
    if not callable(resolver):
        raise ValueError("invoice_resolver_required")
    try:
        inputs = _resolve(claim, resolver)
        with _transaction() as db:
            def guard(event):
                _enabled()
                return _owns(db, event, claim)

            result = finalize_wallet_invoice(db, claim.invoice_id, inputs, claim_guard=guard)
            if result.outcome == Outcome.DISABLED:
                raise _Disabled()
            status = {
                Outcome.ISSUED: Status.ISSUED,
                Outcome.ALREADY_ISSUED: Status.ALREADY_ISSUED,
                Outcome.REVIEW_REQUIRED: Status.REVIEW_REQUIRED,
            }[result.outcome]
            _enabled()
            _acknowledge(db, claim)
        return Result(claim.event_id, status, result.reason)
    except _Disabled:
        return Result(claim.event_id, Status.DISABLED)
    except StaleIssueClaim:
        return Result(claim.event_id, Status.STALE)
    except (PersistenceFailure, SQLAlchemyError, RetryableResolutionError):
        code = _RETRY
    except IntegrityConflict:
        code = "invoice_hold_integrity"
    except AllocationFailure:
        code = "invoice_hold_allocation"
    except InvalidInvocation:
        code = "invoice_hold_input"
    except Exception as exc:
        _log_unexpected_failure(claim, exc)
        code = "invoice_hold_unexpected"
    return _record_failure(claim, code)


def run_once(resolver: Resolver, *, limit: int = 1) -> tuple[Result, ...]:
    """One bounded poll. Scheduling and the trusted policy provider are external."""
    if not settings.WALLET_INVOICE_ISSUANCE_ENABLED:
        return ()
    if not callable(resolver):
        raise ValueError("invoice_resolver_required")
    return tuple(process_claim(claim, resolver) for claim in claim_batch(limit))

def run_forever(resolver: Resolver, *, poll_seconds: float = 5.0,
                stop_event: threading.Event | None = None) -> None:
    if not callable(resolver) or poll_seconds <= 0:
        raise ValueError("invalid_issuance_worker_configuration")
    stopping = stop_event or threading.Event()
    while not stopping.is_set():
        run_once(resolver)
        stopping.wait(poll_seconds)

def main(resolver: Resolver | None = None) -> int:
    if not settings.WALLET_INVOICE_ISSUANCE_ENABLED:
        return 0
    if not callable(resolver):
        raise SystemExit("trusted invoice resolver is required")
    stop = threading.Event()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    run_forever(resolver, stop_event=stop)
    return 0
