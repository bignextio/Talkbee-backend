"""Provisional invoice numbering. No default issuer, issuance or delivery."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from sqlalchemy.orm import Session


_MAX_LENGTH = 16
_MIN_DIGITS = 4


@dataclass(frozen=True, slots=True, kw_only=True)
class NumberingPolicy:
    issuer_scope: str
    series: str

    def __post_init__(self):
        if (type(self.issuer_scope) is not str or len(self.issuer_scope) > 128
                or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", self.issuer_scope)):
            raise ValueError("Invalid invoice issuer scope")
        # Five letters leave room for /YY-YY/ and four digits. Avoid I/O/L.
        if type(self.series) is not str or not re.fullmatch(r"[A-HJKM-NP-Z]{1,5}", self.series):
            raise ValueError("Invalid invoice series")


@dataclass(frozen=True, slots=True)
class InvoiceNumberAllocation:
    sequence_id: UUID
    counter: int
    period: str
    invoice_number: str


def financial_year(issued_at: datetime) -> str:
    """Return the full April-March period of the supplied issue instant."""
    if not isinstance(issued_at, datetime) or issued_at.utcoffset() is None:
        raise ValueError("A timezone-aware issue timestamp is required")
    try:
        local = issued_at.astimezone(ZoneInfo("Asia/Kolkata"))
    except OverflowError as exc:
        raise ValueError("Issue timestamp outside supported range") from exc
    start = local.year if local.month >= 4 else local.year - 1
    if not 1 <= start < 9999:
        raise ValueError("Financial year outside supported range")
    return f"{start:04d}-{start + 1:04d}"


def _scope(policy: NumberingPolicy, issued_at: datetime) -> tuple[str, str, str]:
    if type(policy) is not NumberingPolicy:
        raise ValueError("An explicit numbering policy is required")
    return policy.issuer_scope, policy.series, financial_year(issued_at)


def _format(series: str, period: str, counter: int) -> str:
    if type(counter) is not int or counter < 1:
        raise ValueError("Counter must be a positive integer")
    start, end = period.split("-")
    prefix = f"{series}/{start[-2:]}-{end[-2:]}/"
    if counter >= 10 ** (_MAX_LENGTH - len(prefix)):
        raise OverflowError("Invoice series exhausted for this financial year")
    return f"{prefix}{counter:0{_MIN_DIGITS}d}"


def format_invoice_number(policy: NumberingPolicy, *, issued_at: datetime, counter: int) -> str:
    """Preview a number without reserving it."""
    _, series, period = _scope(policy, issued_at)
    return _format(series, period, counter)


def allocate_invoice_number(
    db: "Session", policy: NumberingPolicy, *, issued_at: datetime
) -> InvoiceNumberAllocation:
    """Allocate once per call after the caller locks and validates an invoice.

    Not idempotent. The caller must issue in this same transaction or roll back.
    """
    from app.core.config import settings

    if not settings.WALLET_INVOICE_ISSUANCE_ENABLED:
        raise RuntimeError("Invoice issuance disabled")
    if not db.in_transaction() or not db.is_active:
        raise RuntimeError("Active caller transaction required")

    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import insert

    from app.models.wallet_invoice_sequence import WalletInvoiceSequence as Sequence

    issuer, series, period = _scope(policy, issued_at)
    if db.get_bind(mapper=Sequence).dialect.name != "postgresql":
        raise RuntimeError("Invoice allocation requires PostgreSQL")
    if any(isinstance(row, Sequence) for rows in (db.new, db.dirty, db.deleted) for row in rows):
        raise RuntimeError("Unexpected unflushed sequence changes")

    scope = dict(issuer_scope=issuer, series=series, period=period)
    with db.no_autoflush:
        db.execute(insert(Sequence).values(**scope).on_conflict_do_nothing(
            constraint="uq_wallet_invoice_sequences_issuer_scope_series_period",
        ))
        # Refresh even if the session cached a counter before another commit.
        row = db.scalars(
            select(Sequence).filter_by(**scope).with_for_update()
            .execution_options(populate_existing=True)
        ).one()
        counter = row.last_value + 1
        number = _format(series, period, counter)
        row.last_value = counter
        db.flush([row])
        return InvoiceNumberAllocation(row.id, counter, period, number)
