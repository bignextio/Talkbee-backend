"""Standalone issuance for trusted internal callers. Roll back on every exception."""

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from uuid import UUID

from pydantic import TypeAdapter, ValidationError
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import OutboxEvent, WalletInvoice, WalletInvoiceDocument, WalletInvoiceSequence
from app.models.coin_purchase import CoinPurchase
from app.schemas.wallet_invoice_financial import (
    Buyer, FinancialInputs, FinancialPolicy, PurchaseFinancials, Seller, State,
)
from app.schemas.wallet_invoice_render import InvoicePresentation
from app.services.wallet_invoice_events import (
    WALLET_INVOICE_ISSUE_EVENT, invoice_issue_deduplication_key, validate_invoice_event,
)
from app.services.wallet_invoice_financial_service import (
    calculate_invoice_financials, jsonb_fields, presentation_fields,
)
from app.services.wallet_invoice_intent_service import InvoiceIntentConflict, _snapshot
from app.services.wallet_invoice_numbering_service import (
    NumberingPolicy, allocate_invoice_number, financial_year, format_invoice_number,
)


@dataclass(frozen=True, slots=True, repr=False)
class IssuerRegistration:
    issuer_scope: str
    seller_gstin: str


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class FinalizationInputs:
    purchase_id: UUID
    user_id: UUID
    policy: FinancialPolicy | dict | None
    buyer: Buyer | dict | None
    place_of_supply: State | dict | None
    package_description: str | None
    numbering: NumberingPolicy | None
    registration: IssuerRegistration | None
    template_version: str | None
    issued_at: datetime


class Outcome(str, Enum):
    DISABLED = "disabled"
    REVIEW_REQUIRED = "review_required"
    ISSUED = "issued"
    ALREADY_ISSUED = "already_issued"


@dataclass(frozen=True, slots=True)
class FinalizationResult:
    outcome: Outcome
    invoice_id: UUID
    invoice_number: str | None = None
    document_id: UUID | None = None
    reason: str | None = None


class FinalizationError(RuntimeError):
    """Safe error codes only. The caller must discard the whole transaction."""


class IntegrityConflict(FinalizationError):
    pass


class InvalidInvocation(FinalizationError):
    pass


class PersistenceFailure(FinalizationError):
    pass


class AllocationFailure(FinalizationError):
    pass


class StaleIssueClaim(FinalizationError):
    """The worker no longer owns the locked issue event."""


class _Review(Exception):
    """Only known business input problems may take this path."""


_MODELS = (CoinPurchase, WalletInvoice, OutboxEvent, WalletInvoiceDocument, WalletInvoiceSequence)
_ISSUE_FIELDS = (
    "sequence_id", "invoice_number", "issued_at", "taxable_amount", "total_tax",
    "seller_snapshot", "buyer_snapshot", "place_of_supply_snapshot", "tax_snapshot",
    "line_items", "tax_components", "template_version", "financial_policy_version",
)


def _check_transaction(db):
    if not db.in_transaction() or not db.is_active:
        raise InvalidInvocation("active_transaction_required")
    bind = db.get_bind(mapper=WalletInvoice)
    if bind.dialect.name != "postgresql" or any(db.get_bind(mapper=m) is not bind for m in _MODELS):
        raise InvalidInvocation("single_postgresql_bind_required")
    if any(isinstance(row, _MODELS) for rows in (db.new, db.dirty, db.deleted) for row in rows):
        raise InvalidInvocation("unflushed_changes")
    connection = db.connection(bind_arguments={"mapper": WalletInvoice})
    if getattr(connection.connection.driver_connection, "autocommit", False):
        raise InvalidInvocation("autocommit_not_supported")


def _locked(db, model, *conditions):
    return db.scalars(select(model).where(*conditions).with_for_update()
                      .execution_options(populate_existing=True)).one_or_none()


def _check_settlement(invoice, purchase):
    try:
        snapshot = _snapshot(purchase)
    except InvoiceIntentConflict:
        raise IntegrityConflict("ineligible_settlement") from None
    if any(getattr(invoice, key) != value for key, value in snapshot.items()):
        raise IntegrityConflict("settlement_mismatch")


def _lock_intent(db, identity, claim_guard):
    # Discover the lock key without taking the invoice lock out of order.
    purchase_id = db.scalar(select(WalletInvoice.purchase_id).where(WalletInvoice.id == identity))
    if purchase_id is None:
        raise IntegrityConflict("missing_invoice")
    purchase = _locked(db, CoinPurchase, CoinPurchase.id == purchase_id)
    invoice = _locked(db, WalletInvoice, WalletInvoice.id == identity)
    if purchase is None or invoice is None or invoice.purchase_id != purchase_id:
        raise IntegrityConflict("intent_changed")
    _check_settlement(invoice, purchase)

    key = invoice_issue_deduplication_key(identity)
    events = db.scalars(select(OutboxEvent).where(or_(
        OutboxEvent.deduplication_key == key,
        and_(OutboxEvent.aggregate_id == identity, OutboxEvent.event_type == WALLET_INVOICE_ISSUE_EVENT),
    )).execution_options(populate_existing=True).with_for_update().limit(2)).all()
    if len(events) != 1 or events[0].aggregate_id != identity:
        raise IntegrityConflict("issue_event_conflict")
    event = events[0]
    try:
        validate_invoice_event(event_type=event.event_type, aggregate_id=event.aggregate_id,
                               payload=event.payload, deduplication_key=event.deduplication_key)
    except ValueError:
        raise IntegrityConflict("invalid_issue_event") from None
    document = _locked(db, WalletInvoiceDocument, WalletInvoiceDocument.invoice_id == identity)
    if claim_guard is not None and not claim_guard(event):
        raise StaleIssueClaim("stale_issue_claim")
    return purchase, invoice, document


def _financials(invoice, description, policy, buyer, place):
    purchase = PurchaseFinancials(
        currency=invoice.currency, package_description=description,
        purchased_coins=invoice.purchased_coins, package_bonus_coins=invoice.package_bonus_coins,
        offer_bonus_coins=invoice.offer_bonus_coins, total_credited_coins=invoice.total_credited_coins,
        original_amount=invoice.original_amount, paid_amount=invoice.paid_amount,
    )
    return FinancialInputs(policy=policy, purchase=purchase, buyer=buyer, place_of_supply=place)


def _projection(inputs):
    result = calculate_invoice_financials(inputs)
    # Validate the available presentation fields without generating a number or words.
    for name, value in presentation_fields(result).items():
        field = InvoicePresentation.model_fields[name]
        TypeAdapter(field.rebuild_annotation()).validate_python(value)
    return dict(**jsonb_fields(result), taxable_amount=result.taxable_amount,
                total_tax=result.total_tax, total_amount=result.total_amount,
                financial_policy_version=inputs.policy.version)


def _prepare(invoice, data):
    if type(data) is not FinalizationInputs:
        raise InvalidInvocation("trusted_inputs_required")
    if data.user_id != invoice.user_id or data.purchase_id != invoice.purchase_id:
        raise IntegrityConflict("input_binding_mismatch")
    if type(data.issued_at) is not datetime or data.issued_at.utcoffset() is None:
        raise InvalidInvocation("invalid_issue_time")
    try:
        instant = data.issued_at.astimezone(timezone.utc)
        financial_year(instant)
    except (OverflowError, ValueError):
        raise InvalidInvocation("invalid_issue_time") from None
    if instant < invoice.paid_at:
        raise InvalidInvocation("issue_before_payment")
    if data.template_version != "v1":
        raise _Review("unsupported_template")
    if data.numbering is None or data.registration is None:
        raise _Review("missing_numbering_policy")
    if type(data.numbering) is not NumberingPolicy or type(data.registration) is not IssuerRegistration:
        raise InvalidInvocation("invalid_numbering_policy")
    try:
        inputs = _financials(invoice, data.package_description, data.policy, data.buyer, data.place_of_supply)
    except ValidationError:
        raise _Review("incomplete_or_unsupported_financial_inputs") from None
    if inputs.policy.regime != "domestic_taxable":
        raise _Review("unsupported_tax_regime")
    if (data.registration.issuer_scope != data.numbering.issuer_scope
            or data.registration.seller_gstin != inputs.policy.seller.gstin):
        raise IntegrityConflict("issuer_registration_mismatch")
    return dict(**_projection(inputs), template_version=data.template_version, issued_at=instant)


def _historical_projection(invoice):
    # Rebuild the versioned inputs using stored JSON only, including exact rate strings.
    policy = dict(invoice.tax_snapshot)
    policy["seller"] = Seller.model_validate_json(json.dumps(invoice.seller_snapshot))
    policy["total_rate"] = Decimal(policy["total_rate"])
    policy["components"] = tuple(dict(c, rate=Decimal(c["rate"])) for c in policy["components"])
    buyer = Buyer.model_validate_json(json.dumps(invoice.buyer_snapshot))
    inputs = _financials(invoice, invoice.line_items[0]["package_description"], policy,
                         buyer, invoice.place_of_supply_snapshot)
    return _projection(inputs)


def _issued_result(db, invoice, document, outcome):
    if document is None or document.template_version != invoice.template_version:
        raise IntegrityConflict("document_conflict")
    if document.status == "pending" and any(getattr(document, field) is not None for field in (
        "object_key", "sha256", "size_bytes", "mime_type", "renderer_version", "generated_at",
    )):
        raise IntegrityConflict("unexpected_pending_artifact")
    if invoice.template_version != "v1" or invoice.issued_at < invoice.paid_at:
        raise IntegrityConflict("invalid_issued_metadata")
    sequence = db.get(WalletInvoiceSequence, invoice.sequence_id, populate_existing=True)
    if sequence is None or sequence.period != financial_year(invoice.issued_at):
        raise IntegrityConflict("sequence_mismatch")
    try:
        policy = NumberingPolicy(issuer_scope=sequence.issuer_scope, series=sequence.series)
        counter = int(invoice.invoice_number.rsplit("/", 1)[-1])
        number = format_invoice_number(policy, issued_at=invoice.issued_at, counter=counter)
        expected = _historical_projection(invoice)
    except (ValueError, TypeError, InvalidOperation, KeyError, IndexError, OverflowError):
        raise IntegrityConflict("invalid_issued_snapshot") from None
    if number != invoice.invoice_number or counter > sequence.last_value:
        raise IntegrityConflict("invalid_issued_number")
    _compare_historical_financials(invoice, expected)
    return FinalizationResult(outcome, invoice.id, invoice.invoice_number, document.id)


def validate_historical_financials(invoice: WalletInvoice) -> None:
    """Validate a fully loaded invoice against its own historical financial policy."""
    _compare_historical_financials(invoice, _historical_projection(invoice))


def _compare_historical_financials(invoice, expected):
    for field, value in expected.items():
        stored = getattr(invoice, field)
        if isinstance(value, (dict, list)):
            # JSON boolean and integer equality must remain distinct.
            if json.dumps(value, sort_keys=True) != json.dumps(stored, sort_keys=True):
                raise IntegrityConflict("issued_json_mismatch")
        elif value != stored:
            raise IntegrityConflict("issued_totals_mismatch")


def _finalize(db, identity, data, resolve_review, claim_guard):
    _check_transaction(db)
    purchase, invoice, document = _lock_intent(db, identity, claim_guard)
    if invoice.status == "issued":
        return _issued_result(db, invoice, document, Outcome.ALREADY_ISSUED)
    if invoice.status not in ("pending", "review_required"):
        raise IntegrityConflict("unsupported_invoice_state")
    if document is not None or any(getattr(invoice, field) is not None for field in _ISSUE_FIELDS):
        raise IntegrityConflict("partial_issuance")
    if invoice.status == "review_required" and not resolve_review:
        return FinalizationResult(Outcome.REVIEW_REQUIRED, identity, reason="resolution_required")
    if resolve_review and invoice.status != "review_required":
        raise InvalidInvocation("review_not_required")
    try:
        if claim_guard is not None and data is None:
            raise _Review("business_inputs_unavailable")
        fields = _prepare(invoice, data)
    except _Review as review:
        if invoice.status == "pending":
            invoice.status = "review_required"
            db.flush([invoice])
        return FinalizationResult(Outcome.REVIEW_REQUIRED, identity, reason=str(review))

    try:
        allocation = allocate_invoice_number(db, data.numbering, issued_at=fields["issued_at"])
    except OverflowError:
        raise AllocationFailure("sequence_exhausted") from None
    for field, value in fields.items():
        setattr(invoice, field, value)
    invoice.sequence_id = allocation.sequence_id
    invoice.invoice_number = allocation.invoice_number
    invoice.status = "issued"
    db.flush([invoice])
    document = WalletInvoiceDocument(invoice_id=identity, status="pending", template_version=invoice.template_version)
    db.add(document)
    db.flush([document])
    db.refresh(invoice)
    db.refresh(document)
    _check_settlement(invoice, purchase)
    if (invoice.status != "issued" or document.invoice_id != identity or document.status != "pending"
            or any(getattr(invoice, field) != value for field, value in fields.items())):
        raise IntegrityConflict("issuance_write_mismatch")
    return _issued_result(db, invoice, document, Outcome.ISSUED)


def finalize_wallet_invoice(
    db: Session, invoice_id: UUID, inputs: FinalizationInputs | None = None, *, resolve_review: bool = False,
    claim_guard: Callable[[OutboxEvent], bool] | None = None,
) -> FinalizationResult:
    """A worker guard checks the locked event. Only a separate trusted caller may resolve review."""
    if not settings.WALLET_INVOICE_ISSUANCE_ENABLED:
        return FinalizationResult(Outcome.DISABLED, invoice_id)
    if type(invoice_id) is not UUID or type(resolve_review) is not bool:
        raise InvalidInvocation("invalid_request")
    if claim_guard is not None and (resolve_review or not callable(claim_guard)):
        raise InvalidInvocation("invalid_claim_guard")
    try:
        with db.no_autoflush:
            return _finalize(db, invoice_id, inputs, resolve_review, claim_guard)
    except FinalizationError:
        raise
    except SQLAlchemyError:
        failure = PersistenceFailure("database_failure")
    except Exception:
        # Never leak driver parameters, raw policy data or provider identifiers.
        failure = FinalizationError("unexpected_finalization_failure")
    raise failure
