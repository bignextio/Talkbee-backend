"""Bank account verification (Cashfree Reverse Penny Drop) API schemas."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

from app.schemas.host_payout import Pagination

RpdStatus = Literal["CREATED", "SUCCESS", "FAILURE", "EXPIRED"]
RpdReversalStatus = Literal["TRANSFER_INITIATED", "TRANSFER_SUCCESS", "PENDING", "FAILED"]


class StatusBadge(BaseModel):
    value: str = Field(description="The raw status value.")
    label: str = Field(description="Short human label, e.g. Verified or Refund pending.")
    tone: Literal["success", "warning", "danger", "info", "neutral"] = Field(
        description="Badge color: success green, warning amber, danger red, info blue, neutral grey."
    )


class BankVerificationStartRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"consent": True}]})
    consent: bool = Field(
        description=(
            "The host agreed that EmoTalker may verify the bank account they pay Rs 1 from, through "
            "Cashfree, and use the UPI ID they pay from for payouts. Must be true."
        )
    )


class RpdPayment(BaseModel):
    valid_until: datetime = Field(description="Pay before this time (about 10 minutes after creation).")
    upi_link: str | None = Field(description="Generic UPI intent (upi://pay?...): opens the UPI app chooser.")
    gpay: str | None = Field(description="Google Pay deep link.")
    phonepe: str | None = Field(description="PhonePe deep link.")
    paytm: str | None = Field(description="Paytm deep link.")
    bhim: str | None = Field(description="BHIM deep link.")
    url: str | None = Field(description="Cashfree hosted payment page, only if enabled on the Cashfree account.")
    qr_code: str | None = Field(description="Base64 PNG QR code to scan from another phone.")


class BankVerificationData(BaseModel):
    verification_id: str = Field(description="Our ID for the Reverse Penny Drop request.")
    ref_id: str | None = Field(description="Cashfree's reference ID for the request.")
    status: RpdStatus = Field(
        description=(
            "CREATED: waiting for the customer's Rs 1 payment. SUCCESS: paid; bank details are known. "
            "FAILURE: the payment failed. EXPIRED: not paid within the link's validity (10 minutes)."
        )
    )
    status_display: StatusBadge
    reversal_status: RpdReversalStatus | None = Field(
        description="Refund of the Rs 1: PENDING, TRANSFER_INITIATED, TRANSFER_SUCCESS or FAILED. Null until known."
    )
    reversal_display: StatusBadge | None
    masked_bank_account: str | None = Field(description="Paying bank account, all but the last 4 digits masked.")
    ifsc: str | None
    upi: str | None = Field(description="UPI ID the customer paid from, when Cashfree reports it.")
    name_at_bank: str | None = Field(description="Account holder name reported by the bank.")
    account_type: str | None = Field(description="As reported by Cashfree, e.g. SAVINGS.")
    utr: str | None = Field(description="Bank reference number of the Rs 1 payment.")
    name_match_score: str | None = Field(description="Cashfree's name match score, as sent by Cashfree.")
    name_match_result: str | None = Field(description="Cashfree's name match result, e.g. POOR_PARTIAL_MATCH.")
    added_on: datetime | None = Field(description="When Cashfree created the request.")
    processed_on: datetime | None = Field(description="When Cashfree processed the payment.")
    penny_collected_on: datetime | None = Field(description="When the Rs 1 was collected.")
    last_checked_at: datetime | None = Field(description="Last status check with Cashfree.")
    error_code: str | None = Field(description="Code of the last failed status check, if any.")
    is_final: bool = Field(description="True when no further changes are expected; refresh then calls nothing.")
    payment: RpdPayment | None = Field(
        description="How to pay the Rs 1, while the request is CREATED and still valid. Null otherwise."
    )
    created_at: datetime


_EXAMPLE = {
    "verification_id": "rpd_4f1c2b7e9a0d4c3b8e6f5a1b2c3d4e5f",
    "ref_id": "213265",
    "status": "SUCCESS",
    "status_display": {"value": "SUCCESS", "label": "Verified", "tone": "success"},
    "reversal_status": "PENDING",
    "reversal_display": {"value": "PENDING", "label": "Refund pending", "tone": "warning"},
    "masked_bank_account": "XXXXXXXXXX1191",
    "ifsc": "YESB0000262",
    "upi": "success@upi",
    "name_at_bank": "JOHN DOE",
    "account_type": "SAVINGS",
    "utr": "334512345678",
    "name_match_score": "90",
    "name_match_result": "GOOD_PARTIAL_MATCH",
    "added_on": "2026-12-23T12:34:47+05:30",
    "processed_on": "2026-12-23T12:36:02+05:30",
    "penny_collected_on": "2026-12-23T12:35:10+05:30",
    "last_checked_at": "2026-12-23T07:06:11Z",
    "error_code": None,
    "is_final": False,
    "payment": None,
    "created_at": "2026-12-23T07:04:40Z",
}


class BankVerificationResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": _EXAMPLE}]})
    success: bool = True
    data: BankVerificationData


class BankVerificationRefreshData(BankVerificationData):
    refreshed: bool = Field(description="False when the verification was already final and Cashfree was not called.")


class BankVerificationRefreshResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {**_EXAMPLE, "refreshed": True}}]})
    success: bool = True
    data: BankVerificationRefreshData


class BankVerificationStartData(BankVerificationData):
    reused: bool = Field(description="True when a still-payable request already existed and is returned instead.")


class BankVerificationStartResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        **_EXAMPLE, "status": "CREATED", "status_display": {"value": "CREATED", "label": "Waiting for payment", "tone": "info"},
        "reversal_status": None, "reversal_display": None, "masked_bank_account": None, "ifsc": None, "upi": None,
        "name_at_bank": None, "account_type": None, "utr": None, "name_match_score": None, "name_match_result": None,
        "processed_on": None, "penny_collected_on": None, "reused": False,
        "payment": {"valid_until": "2026-12-23T07:14:40Z",
                    "upi_link": "upi://pay?pa=yespay.cpisprod01@yesbankltd&pn=Cashfree&tn=BAV&am=1.00&cu=INR&tr=100173",
                    "gpay": "tez://upi/pay?pa=yespay.cpisprod01@yesbankltd&am=1.00&cu=INR&tr=100173",
                    "phonepe": "phonepe://pay?pa=yespay.cpisprod01@yesbankltd&am=1.00&cu=INR&tr=100173",
                    "paytm": "paytmmp://pay?pa=yespay.cpisprod01@yesbankltd&am=1.00&cu=INR&tr=100173",
                    "bhim": None, "url": None, "qr_code": "iVBORw0KGgoAAAANSUhEUgAA..."},
    }}]})
    success: bool = True
    data: BankVerificationStartData


class AdminBankVerificationUser(BaseModel):
    id: UUID
    name: str | None
    email: str


class AdminBankVerificationData(BankVerificationData):
    user: AdminBankVerificationUser
    environment: str = Field(description="sandbox or production.")
    updated_at: datetime


class AdminBankVerificationResponse(BaseModel):
    success: bool = True
    data: AdminBankVerificationData


class AdminBankVerificationListData(BaseModel):
    items: list[AdminBankVerificationData]
    pagination: Pagination


class AdminBankVerificationListResponse(BaseModel):
    success: bool = True
    data: AdminBankVerificationListData
