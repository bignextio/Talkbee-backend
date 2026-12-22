"""Admin wallet invoice schemas: /api/v1/admin/invoices."""

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.host_payout import Pagination

_SUMMARY = {
    "id": "11111111-1111-4111-8111-111111111111",
    "invoice_number": "EMT/2026-27/000123",
    "status": "issued",
    "document_status": "ready",
    "user_id": "33333333-3333-4333-8333-333333333333",
    "user_email": "asha@example.com",
    "user_name": "Asha Nair",
    "purchase_id": "44444444-4444-4444-8444-444444444444",
    "issued_at": "2026-12-20T10:01:00Z",
    "paid_at": "2026-12-20T10:00:00Z",
    "created_at": "2026-12-20T10:00:05Z",
    "payment_provider": "razorpay",
    "payment_reference": "pay_ABC123",
    "currency": "INR",
    "total_credited_coins": 110,
    "taxable_amount": "100.00",
    "total_tax": "18.00",
    "total_amount": "118.00",
}


class AdminInvoiceSummary(BaseModel):
    id: UUID
    invoice_number: str | None = Field(description="Set once the invoice is issued.")
    status: Literal["pending", "review_required", "issued", "failed"] = Field(
        description="issued invoices are final; review_required needs finance to check the tax inputs.",
    )
    document_status: Literal["pending", "processing", "ready", "failed"] | None = Field(
        description="State of the PDF. Only ready PDFs can be downloaded; null before the PDF is queued.",
    )
    user_id: UUID = Field(description="App user who bought the coins.")
    user_email: str | None
    user_name: str | None
    purchase_id: UUID = Field(description="The coin purchase this invoice is for.")
    issued_at: datetime | None
    paid_at: datetime | None
    created_at: datetime
    payment_provider: str | None
    payment_reference: str | None = Field(description="Payment ID from the payment provider.")
    currency: str | None
    total_credited_coins: int | None
    taxable_amount: Decimal | None = Field(description="Amount before tax, two decimals.")
    total_tax: Decimal | None
    total_amount: Decimal | None = Field(description="Amount paid including tax, two decimals.")


class AdminInvoiceDetail(AdminInvoiceSummary):
    purchased_coins: int | None
    package_bonus_coins: int | None
    offer_bonus_coins: int | None
    original_amount: Decimal | None = Field(description="Package price before any offer discount.")
    paid_amount: Decimal | None
    seller: dict[str, Any] | None = Field(description="Seller as printed: legal_name, address lines, state, gstin.")
    buyer: dict[str, Any] | None = Field(description="Buyer as printed: name, email, billing_address, billing_state.")
    place_of_supply: dict[str, Any] | None = Field(description="name and GST state code.")
    line_items: list[dict[str, Any]] | None
    tax_components: list[dict[str, Any]] | None = Field(description="CGST/SGST or IGST with rate (percent) and amount.")


class AdminInvoiceListData(BaseModel):
    items: list[AdminInvoiceSummary]
    pagination: Pagination


class AdminInvoiceListResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "items": [_SUMMARY],
        "pagination": {"page": 1, "page_size": 20, "total": 1, "total_pages": 1},
    }}]})
    success: bool = True
    data: AdminInvoiceListData


class AdminInvoiceDetailResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        **_SUMMARY,
        "purchased_coins": 100, "package_bonus_coins": 10, "offer_bonus_coins": 0,
        "original_amount": "118.00", "paid_amount": "118.00",
        "seller": {"legal_name": "BigNext Technologies Private Limited", "address": ["Bengaluru"],
                   "state": {"name": "Karnataka", "code": "29"}, "gstin": "29ABCDE1234F1Z5"},
        "buyer": {"name": "Asha Nair", "email": "asha@example.com", "billing_address": ["Kochi"],
                  "billing_state": {"name": "Kerala", "code": "32"}},
        "place_of_supply": {"name": "Kerala", "code": "32"},
        "line_items": [{"package_description": "Starter pack", "sac": "998439", "taxable_value": "100.00"}],
        "tax_components": [{"name": "IGST", "rate": "18.000000", "amount": "18.00"}],
    }}]})
    success: bool = True
    data: AdminInvoiceDetail
