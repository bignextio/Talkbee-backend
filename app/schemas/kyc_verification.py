"""Request and response models for PAN, DigiLocker, UPI and KYC status APIs."""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

PanStatus = Literal["PENDING", "VERIFIED", "INVALID", "FAILED", "EXPIRED", "CANCELLED"]
UpiStatus = Literal["PENDING", "VALID", "INVALID", "ACCOUNT_BLOCKED", "FAILED", "EXPIRED"]
NameMatchResult = Literal["EXACT_MATCH", "MATCH", "PARTIAL_MATCH", "NO_MATCH", "UNAVAILABLE"]


# ---------------------------------------------------------------- requests


class PanVerificationRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"pan": "ABCDE1234F", "customer_name": "John Snow", "consent": True}
    ]})
    pan: str = Field(description="PAN: five letters, four digits, one letter. Case and spaces are ignored.", max_length=20)
    customer_name: str = Field(description="Name as the customer says it appears on the PAN.", max_length=100)
    consent: bool = Field(description="Must be true: the customer explicitly agreed to PAN verification.")


class DigiLockerRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"consent": True, "customer_name": "John Snow"}
    ]})
    consent: bool = Field(description="Must be true: the customer agreed to share their PAN from DigiLocker.")
    customer_name: str | None = Field(
        default=None, max_length=100,
        description="Optional. When given, it is matched against the name on the DigiLocker PAN.",
    )


class UpiVerificationRequest(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"vpa": "john@okaxis", "customer_name": "John Snow", "consent": True}
    ]})
    vpa: str = Field(description="UPI ID (VPA), e.g. name@bank. Spaces are removed.", max_length=255)
    customer_name: str = Field(description="Account holder name as the customer gives it.", max_length=100)
    consent: bool = Field(description="Must be true: the customer explicitly agreed to a UPI penny drop verification.")


# ---------------------------------------------------------------- shared


class NameMatchData(BaseModel):
    customer_name: str | None = None
    registered_name: str | None = None
    match_score: int | None = None
    match_result: NameMatchResult | None = None


class ProviderNameMatchData(BaseModel):
    score: str | None = None
    result: str | None = None


# ---------------------------------------------------------------- PAN

_PAN_EXAMPLE = {
    "verification_id": "pan_4f9c1e0d2b6a4d6f9a3e1c2b7d8e9f01",
    "verification_method": "DIRECT",
    "status": "VERIFIED",
    "provider_status": "VALID",
    "masked_pan": "XXXXXX234F",
    "category": "Individual",
    "aadhaar_linked": True,
    "name_match": {"customer_name": "John Snow", "registered_name": "JOHN SNOW", "match_score": 100, "match_result": "EXACT_MATCH"},
    "provider_name_match": {"score": "100.00", "result": "DIRECT_MATCH"},
    "error_code": None,
    "reused": False,
    "verified_at": "2026-12-18T10:00:00Z",
    "created_at": "2026-12-18T09:59:58Z",
}


class PanVerificationData(BaseModel):
    verification_id: str
    verification_method: Literal["DIRECT", "DIGILOCKER"]
    status: PanStatus
    provider_status: str | None = None
    masked_pan: str | None = None
    category: str | None = None
    aadhaar_linked: bool | None = None
    name_match: NameMatchData
    provider_name_match: ProviderNameMatchData
    error_code: str | None = None
    reused: bool = False
    verified_at: datetime | None = None
    created_at: datetime


class PanVerificationResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": _PAN_EXAMPLE}]})
    success: bool = True
    data: PanVerificationData


class DigiLockerSessionData(BaseModel):
    verification_id: str
    status: PanStatus
    provider_status: str | None = None
    authorization_url: str | None = None
    created_at: datetime


class DigiLockerSessionResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "verification_id": "dgl_0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e",
        "status": "PENDING",
        "provider_status": "PENDING",
        "authorization_url": "https://verification-test.cashfree.com/dgl/h7562ci7us0",
        "created_at": "2026-12-18T10:00:00Z",
    }}]})
    success: bool = True
    data: DigiLockerSessionData


class DigiLockerDocumentResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        **_PAN_EXAMPLE,
        "verification_id": "dgl_0b1c2d3e4f5a6b7c8d9e0f1a2b3c4d5e",
        "verification_method": "DIGILOCKER",
        "provider_status": "SUCCESS",
        "aadhaar_linked": None,
        "provider_name_match": {"score": None, "result": None},
    }}]})
    success: bool = True
    data: PanVerificationData


# ---------------------------------------------------------------- UPI

_UPI_EXAMPLE = {
    "verification_id": "upi_9a8b7c6d5e4f30211f2e3d4c5b6a7980",
    "status": "VALID",
    "provider_status": "VALID",
    "vpa": "john@okaxis",
    "name_at_bank": "JOHN SNOW",
    "name_match": {"customer_name": "John Snow", "registered_name": "JOHN SNOW", "match_score": 100, "match_result": "EXACT_MATCH"},
    "provider_name_match": {"score": "100", "result": "MATCH"},
    "ifsc": "UTIB0000001",
    "masked_bank_account": "XXXXXXXX1234",
    "bank_name": "Axis Bank",
    "bank_branch": "Bengaluru Main",
    "bank_city": "Bengaluru",
    "bank_state": "Karnataka",
    "utr": "123456789012",
    "error_code": None,
    "reused": False,
    "verified_at": "2026-12-18T10:05:00Z",
    "created_at": "2026-12-18T10:04:57Z",
}


class UpiVerificationData(BaseModel):
    verification_id: str
    status: UpiStatus
    provider_status: str | None = None
    vpa: str
    name_at_bank: str | None = None
    name_match: NameMatchData
    provider_name_match: ProviderNameMatchData
    ifsc: str | None = None
    masked_bank_account: str | None = None
    bank_name: str | None = None
    bank_branch: str | None = None
    bank_city: str | None = None
    bank_state: str | None = None
    utr: str | None = None
    error_code: str | None = None
    reused: bool = False
    verified_at: datetime | None = None
    created_at: datetime


class UpiVerificationResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": _UPI_EXAMPLE}]})
    success: bool = True
    data: UpiVerificationData


class PaginationData(BaseModel):
    page: int
    page_size: int
    total: int
    total_pages: int


class UpiHistoryData(BaseModel):
    items: list[UpiVerificationData]
    pagination: PaginationData


class UpiHistoryResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "items": [_UPI_EXAMPLE],
        "pagination": {"page": 1, "page_size": 20, "total": 1, "total_pages": 1},
    }}]})
    success: bool = True
    data: UpiHistoryData


# ---------------------------------------------------------------- KYC


class KycPanSummary(BaseModel):
    status: PanStatus
    verification_method: Literal["DIRECT", "DIGILOCKER"]
    masked_pan: str | None = None
    name_match_result: NameMatchResult | None = None
    verified_at: datetime | None = None


class KycUpiSummary(BaseModel):
    status: UpiStatus
    vpa: str
    name_match_result: NameMatchResult | None = None
    verified_at: datetime | None = None


class KycBankSummary(BaseModel):
    verification_id: str
    status: Literal["CREATED", "SUCCESS", "FAILURE", "EXPIRED"] = Field(
        description="Latest Reverse Penny Drop bank verification (the newest SUCCESS if there is one)."
    )
    upi: str | None = Field(default=None, description="UPI ID the Rs 1 was paid from; payouts go here.")
    masked_bank_account: str | None = None
    ifsc: str | None = None
    verified_at: datetime | None = None


class KycPayoutAccount(BaseModel):
    method: Literal["BANK_ACCOUNT", "UPI"] = Field(
        description="BANK_ACCOUNT: verified by paying Rs 1 (Reverse Penny Drop). UPI: verified UPI ID (older method)."
    )
    vpa: str = Field(description="UPI ID payouts are sent to.")
    name_at_bank: str | None = None
    masked_bank_account: str | None = None
    ifsc: str | None = None


class KycStatusData(BaseModel):
    pan: KycPanSummary | None = None
    upi: KycUpiSummary | None = None
    bank: KycBankSummary | None = None
    pan_upi_name_match_result: NameMatchResult = Field(
        description="PAN name against the payout account's bank name (bank verification if any, else UPI)."
    )
    payout_account: KycPayoutAccount | None = Field(
        default=None, description="Where payouts go. Set only when kyc_status is VERIFIED."
    )
    kyc_status: Literal["NOT_STARTED", "PENDING", "NOT_VERIFIED", "PARTIALLY_VERIFIED", "VERIFIED"]


class KycStatusResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "pan": {"status": "VERIFIED", "verification_method": "DIRECT", "masked_pan": "XXXXXX234F",
                "name_match_result": "EXACT_MATCH", "verified_at": "2026-12-18T10:00:00Z"},
        "upi": {"status": "VALID", "vpa": "john@okaxis", "name_match_result": "MATCH",
                "verified_at": "2026-12-18T10:05:00Z"},
        "pan_upi_name_match_result": "EXACT_MATCH",
        "kyc_status": "VERIFIED",
    }}]})
    success: bool = True
    data: KycStatusData


class VerificationErrorResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"detail": "Verification could not be completed. Please try again later."}]})
    detail: str


# ---------------------------------------------------------------- Admin KYC


class AdminKycPanSummary(KycPanSummary):
    registered_name: str | None = Field(default=None, description="Name on the PAN as the provider returned it.")


class AdminKycUpiSummary(KycUpiSummary):
    name_at_bank: str | None = Field(default=None, description="Account holder name the bank returned.")


class AdminKycBankSummary(KycBankSummary):
    name_at_bank: str | None = Field(default=None, description="Account holder name the bank returned.")


class AdminKycData(KycStatusData):
    pan: AdminKycPanSummary | None = None
    upi: AdminKycUpiSummary | None = None
    bank: AdminKycBankSummary | None = None
    has_pan_document: bool = Field(description="Whether a DigiLocker PAN PDF is stored and can be downloaded.")


class AdminKycResponse(BaseModel):
    model_config = ConfigDict(json_schema_extra={"examples": [{"success": True, "data": {
        "pan": {"status": "VERIFIED", "verification_method": "DIGILOCKER", "masked_pan": "XXXXXX234F",
                "name_match_result": "EXACT_MATCH", "verified_at": "2026-12-18T10:00:00Z",
                "registered_name": "JOHN SNOW"},
        "upi": {"status": "VALID", "vpa": "john@okaxis", "name_match_result": "MATCH",
                "verified_at": "2026-12-18T10:05:00Z", "name_at_bank": "JOHN SNOW"},
        "pan_upi_name_match_result": "EXACT_MATCH",
        "kyc_status": "VERIFIED",
        "has_pan_document": True,
    }}]})
    success: bool = True
    data: AdminKycData
