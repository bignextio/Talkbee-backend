"""Unit tests for KYC validation, name matching, encryption and the Cashfree client.

No database and no network: Cashfree is replaced by httpx.MockTransport.
"""

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import Settings
from app.services import kyc_verification_service as kyc
from app.services.cashfree_client import CashfreeAPIError, CashfreeClient, CashfreeNotConfiguredError
from app.services.kyc_crypto import KycCrypto, KycCryptoConfigurationError
from app.services.kyc_validation import (
    KycValidationError,
    mask_account,
    mask_pan,
    mask_vpa,
    normalize_customer_name,
    normalize_pan,
    normalize_vpa,
)
from app.services.name_matching import match_names

SECRET = "cf-test-secret-do-not-log"
KEY = "ab" * 32


def make_settings(**overrides) -> Settings:
    values = {
        "DATABASE_URL": "postgresql+psycopg://u@localhost/x_test",
        "JWT_SECRET_KEY": "x" * 64,
        "CASHFREE_CLIENT_ID": "cf-client-id",
        "CASHFREE_CLIENT_SECRET": SecretStr(SECRET),
        "KYC_ENCRYPTION_KEY": SecretStr(KEY),
    }
    values.update(overrides)
    return Settings.model_construct(**{**Settings().model_dump(), **values})


def run(coro):
    return asyncio.run(coro)


# ------------------------------------------------------------------ PAN


@pytest.mark.parametrize("raw", ["ABCDE1234F", "abcde1234f", "  AbCdE 1234 f "])
def test_valid_and_lowercase_pan_normalized(raw):
    assert normalize_pan(raw) == "ABCDE1234F"


@pytest.mark.parametrize("raw", ["", "ABCD1234F", "ABCDE12345", "1BCDE1234F", "ABCDE1234", "ABCDE-1234F", None, 123])
def test_invalid_pan_rejected(raw):
    with pytest.raises(KycValidationError) as exc:
        normalize_pan(raw)
    assert exc.value.message_key == "verification.invalid_pan"


def test_pan_masking():
    assert mask_pan("ABCDE1234F") == "XXXXXX234F"
    assert mask_pan(None) is None


# ------------------------------------------------------------------ VPA


@pytest.mark.parametrize("raw,expected", [
    ("success@upi", "success@upi"),
    (" John.Snow-1@OkAxis ", "john.snow-1@okaxis"),
    ("98765 43210@ybl", "9876543210@ybl"),
])
def test_valid_vpa(raw, expected):
    assert normalize_vpa(raw) == expected


@pytest.mark.parametrize("raw", ["", "john", "john@@upi", "jo@hn@upi", "john@", "@upi", "jo hn!@upi",
                                 "john@up i!", "a" * 260 + "@upi", "j@upi", None])
def test_invalid_vpa(raw):
    with pytest.raises(KycValidationError) as exc:
        normalize_vpa(raw)
    assert exc.value.message_key == "verification.invalid_vpa"


def test_vpa_and_account_masking():
    assert mask_vpa("johnsnow@upi") == "jo***@upi"
    assert mask_account("123456789012") == "XXXXXXXX9012"


@pytest.mark.parametrize("raw", ["", " ", "J", "John<script>", "J0hn", "x" * 101])
def test_invalid_customer_name(raw):
    with pytest.raises(KycValidationError):
        normalize_customer_name(raw)


def test_customer_name_whitespace_normalized():
    assert normalize_customer_name("  John   Snow ") == "John Snow"


# ------------------------------------------------------------------ names


def test_name_exact_match():
    result = match_names("John Snow", "JOHN SNOW", threshold=80)
    assert (result.match_score, result.match_result) == (100, "EXACT_MATCH")
    assert result.as_dict()["registered_name"] == "JOHN SNOW"


@pytest.mark.parametrize("customer,registered", [
    ("Snow John", "JOHN SNOW"),          # order
    ("J Snow", "JOHN SNOW"),             # initial
    ("John Snow", "JOHN AEGON SNOW"),    # middle name
    ("Mr. John Snow", "JOHN SNOW"),      # title and punctuation
])
def test_name_match_variants(customer, registered):
    result = match_names(customer, registered, threshold=80)
    assert result.match_result in ("MATCH", "EXACT_MATCH"), result


def test_name_partial_match():
    result = match_names("John Snow", "JOHN STARK", threshold=80)
    assert result.match_result == "PARTIAL_MATCH", result


def test_name_mismatch():
    result = match_names("John Snow", "ARYA STARK", threshold=80)
    assert result.match_result == "NO_MATCH"
    assert result.match_score < 50


def test_name_unavailable():
    assert match_names("John Snow", None, threshold=80).match_result == "UNAVAILABLE"
    assert match_names(None, "JOHN", threshold=80).match_score is None


# ------------------------------------------------------------------ crypto


def test_encryption_round_trip_and_context_binding():
    crypto = KycCrypto(make_settings())
    blob = crypto.encrypt("ABCDE1234F", context="pan")
    assert b"ABCDE1234F" not in blob
    assert crypto.decrypt(blob, context="pan") == "ABCDE1234F"
    with pytest.raises(ValueError):
        crypto.decrypt(blob, context="bank-account")
    assert crypto.lookup_hash("ABCDE1234F", context="pan") == crypto.lookup_hash("ABCDE1234F", context="pan")
    assert "ABCDE1234F" not in crypto.lookup_hash("ABCDE1234F", context="pan")


@pytest.mark.parametrize("key", ["", "short", "zz" * 32])
def test_missing_encryption_key_fails_safely(key):
    with pytest.raises(KycCryptoConfigurationError):
        KycCrypto(make_settings(KYC_ENCRYPTION_KEY=SecretStr(key)))


# ------------------------------------------------------------------ client


def client_with(handler, **overrides) -> CashfreeClient:
    return CashfreeClient(make_settings(**overrides), transport=httpx.MockTransport(handler))


def test_client_sends_documented_headers_and_base_url():
    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["headers"] = request.headers
        return httpx.Response(200, json={"ok": True})

    client = client_with(handler)
    run(client.request("POST", "/pan", json={"pan": "ABCDE1234F"}))
    assert seen["url"] == "https://sandbox.cashfree.com/verification/pan"
    assert seen["headers"]["x-client-id"] == "cf-client-id"
    assert seen["headers"]["x-client-secret"] == SECRET
    assert seen["headers"]["x-api-version"] == "2024-12-01"
    assert seen["headers"]["content-type"] == "application/json"
    run(client.aclose())


def test_production_base_url():
    assert make_settings(CASHFREE_ENV="production").cashfree_verification_base_url == (
        "https://api.cashfree.com/verification"
    )


def test_client_requires_credentials():
    client = client_with(lambda r: httpx.Response(200, json={}), CASHFREE_CLIENT_SECRET=SecretStr(""))
    assert not client.is_configured()
    with pytest.raises(CashfreeNotConfiguredError):
        run(client.request("POST", "/pan", json={}))


@pytest.mark.parametrize("status,body,code", [
    (401, {"type": "authentication_error", "code": "authentication_failed", "message": "Invalid clientId"}, "authentication_failed"),
    (403, {"type": "authentication_error", "code": "ip_validation_failed", "message": "IP 1.2.3.4 not whitelisted"}, "ip_validation_failed"),
    (500, "not json", "http_500"),
    (400, {"type": "validation_error", "code": "bad code with spaces"}, "http_400"),
])
def test_provider_errors_are_normalized_and_secrets_never_logged(status, body, code, caplog):
    def handler(request):
        if isinstance(body, dict):
            return httpx.Response(status, json=body)
        return httpx.Response(status, text=body)

    caplog.set_level(logging.DEBUG)
    with pytest.raises(CashfreeAPIError) as exc:
        run(client_with(handler).request("POST", "/pan", json={"pan": "ABCDE1234F"}))
    assert exc.value.http_status == status
    assert exc.value.code == code
    assert SECRET not in caplog.text
    assert "ABCDE1234F" not in caplog.text
    assert "1.2.3.4" not in caplog.text


def test_timeout_is_normalized_without_retry():
    calls = []

    def handler(request):
        calls.append(1)
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(CashfreeAPIError) as exc:
        run(client_with(handler).request("POST", "/upi/penny-drop", json={}))
    assert exc.value.is_timeout
    assert len(calls) == 1


def test_malformed_success_body():
    with pytest.raises(CashfreeAPIError) as exc:
        run(client_with(lambda r: httpx.Response(200, text="<html>")).request("GET", "/digilocker"))
    assert exc.value.code == "malformed_response"


def test_rate_limit_retry_after_parsed():
    def handler(request):
        return httpx.Response(429, json={"type": "rate_limit_error", "code": "too_many_requests_per_ip"},
                              headers={"Retry-After": "30"})

    with pytest.raises(CashfreeAPIError) as exc:
        run(client_with(handler).request("POST", "/pan", json={}))
    assert exc.value.retry_after == 30


# ------------------------------------------------------------------ mapping


@pytest.mark.parametrize("error,record_status,http,key", [
    (CashfreeAPIError(401, "authentication_error", "authentication_failed"), "FAILED", 503, "verification.provider_unavailable"),
    (CashfreeAPIError(403, "authentication_error", "ip_validation_failed"), "FAILED", 503, "verification.provider_unavailable"),
    (CashfreeAPIError(400, "validation_error", "user_consent.timestamp_value_invalid"), "FAILED", 503, "verification.provider_unavailable"),
    (CashfreeAPIError(422, "validation_error", "insufficient_balance"), "FAILED", 503, "verification.provider_unavailable"),
    (CashfreeAPIError(422, "validation_error", "fraud_account"), "FAILED", 422, "verification.rejected"),
    (CashfreeAPIError(422, "validation_error", "verification_already_under_process"), "FAILED", 409, "verification.in_progress"),
    (CashfreeAPIError(409, "validation_error", "verification_id_already_exists"), "FAILED", 409, "verification.in_progress"),
    (CashfreeAPIError(429, "rate_limit_error", "too_many_requests_per_operation"), "FAILED", 429, "verification.provider_rate_limited"),
    (CashfreeAPIError(502, "internal_error", "beneficiary_bank_offline"), "FAILED", 502, "verification.provider_failed"),
    (CashfreeAPIError(None, "network_error", "provider_timeout"), "FAILED", 504, "verification.provider_timeout"),
    (CashfreeAPIError(400, "validation_error", "vpa_value_invalid"), "INVALID", 422, "verification.invalid_vpa"),
])
def test_provider_error_mapping_never_succeeds(error, record_status, http, key):
    status, app_error = kyc.map_provider_error(error, "upi")
    assert (status, app_error.status_code, app_error.message_key) == (record_status, http, key)
    assert status not in ("VERIFIED", "VALID")


@pytest.mark.parametrize("data,expected", [
    ({"valid": True, "pan_status": "VALID"}, "VERIFIED"),
    ({"valid": True}, "VERIFIED"),
    ({"valid": False, "message": "Invalid PAN"}, "INVALID"),
    ({"valid": True, "pan_status": "DEACTIVATED"}, "INVALID"),
    ({"valid": None, "pan_status": "SOMETHING_NEW"}, "FAILED"),
    ({}, "FAILED"),
    ({"valid": "true"}, "FAILED"),
])
def test_pan_status_mapping(data, expected):
    assert kyc._pan_status(data)[0] == expected


def test_upi_payload_matches_cashfree_schema():
    consent_at = datetime(2026, 12, 18, 10, 5, 7, 123456, tzinfo=timezone.utc)
    record = SimpleNamespace(
        verification_id="upi_" + "a" * 32,
        vpa="john@okaxis",
        customer_name="John Snow",
        merchant_user_id="0f8b1a52-1f6c-4c39-8a8b-9b2c7c0d1e2f",
        consent_timestamp=consent_at,
        consent_purpose=make_settings().CASHFREE_UPI_CONSENT_PURPOSE,
    )
    payload = kyc.upi_penny_drop_payload(record)
    assert set(payload) == {"verification_id", "vpa", "name", "merchant_user_id", "user_consent"}
    assert re.fullmatch(r"[A-Za-z0-9._-]{1,50}", payload["verification_id"])
    consent = payload["user_consent"]
    assert consent == {
        "obtained": True,
        "type": "EXPLICIT",
        "timestamp": "2026-12-18T10:05:07Z",
        "purpose": "Verify host UPI ID for EmoTalker payouts",
    }
    assert 20 <= len(consent["purpose"]) <= 100
    # Cashfree rejected underscores-only text (purpose_value_invalid); use words.
    assert re.fullmatch(r"[A-Za-z ]+", consent["purpose"])
    assert len(payload["merchant_user_id"]) <= 100
    json.dumps(payload)


def test_digilocker_payload():
    payload = kyc.digilocker_create_payload("dgl_x", make_settings(CASHFREE_DIGILOCKER_REDIRECT_URL="https://emotalker.com/kyc/done"))
    assert payload["document_requested"] == ["PAN"]
    assert payload["redirect_url"] == "https://emotalker.com/kyc/done"
    assert len(payload["purpose"]) <= 50 and len(payload["company_name"]) <= 50
    assert "redirect_url" not in kyc.digilocker_create_payload("dgl_x", make_settings())
