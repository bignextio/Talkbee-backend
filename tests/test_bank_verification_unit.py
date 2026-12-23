"""Cashfree Reverse Penny Drop status: request, retries, errors and parsing.

Cashfree is an httpx.MockTransport; nothing leaves the machine.
"""

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import settings
from app.models.bank_verification import BankVerification
from app.services import bank_verification_service as bank
from app.services.cashfree_client import CashfreeAPIError, CashfreeClient

SUCCESS = {
    "bank_account": "26291800001191", "ifsc": "YESB0000262", "upi": "success@upi",
    "name_at_bank": "JOHN DOE", "verification_id": "rpd_1", "ref_id": "33", "utr": "334512",
    "status": "SUCCESS", "name_match_score": "90", "name_match_result": "GOOD_PARTIAL_MATCH",
    "added_on": "2023-06-27T12:34:47+05:30", "processed_on": "2023-06-27T18:15:02+05:30",
    "penny_collected_on": "2022-10-27T12:40:10+05:30", "reversal_status": "PENDING",
    "account_type": "SAVINGS",
}


@pytest.fixture
def config(monkeypatch):
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_ID", "cf-id")
    monkeypatch.setattr(settings, "CASHFREE_CLIENT_SECRET", SecretStr("cf-secret"))
    monkeypatch.setattr(settings, "CASHFREE_ENV", "sandbox")
    return settings


def _client(config, *responses):
    seen = []
    queue = list(responses)

    def handler(request):
        seen.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        status, body = item
        return httpx.Response(status, json=body)

    return CashfreeClient(config, transport=httpx.MockTransport(handler)), seen


def _run(coro):
    return asyncio.run(coro)


async def _no_sleep(_):
    return None


@pytest.mark.parametrize("kwargs", [{}, {"verification_id": "a", "ref_id": "1"},
                                    {"verification_id": "bad id"}, {"verification_id": "x" * 51},
                                    {"ref_id": "12a"}, {"ref_id": ""}])
def test_exactly_one_valid_identifier_is_required(kwargs):
    with pytest.raises(bank.BankVerificationInputError):
        bank.status_query(**kwargs)


def test_status_is_fetched_by_either_identifier(config):
    client, seen = _client(config, (200, SUCCESS), (200, SUCCESS))
    assert _run(bank.fetch_rpd_status(client, verification_id="rpd_1"))["status"] == "SUCCESS"
    _run(bank.fetch_rpd_status(client, ref_id="33"))
    assert [str(r.url) for r in seen] == [
        "https://sandbox.cashfree.com/verification/remitter/status?verification_id=rpd_1",
        "https://sandbox.cashfree.com/verification/remitter/status?ref_id=33",
    ]
    assert seen[0].method == "GET"
    assert seen[0].headers["x-client-id"] == "cf-id" and seen[0].headers["x-client-secret"] == "cf-secret"


def test_production_uses_the_live_host(config, monkeypatch):
    monkeypatch.setattr(settings, "CASHFREE_ENV", "production")
    client, seen = _client(config, (200, SUCCESS))
    _run(bank.fetch_rpd_status(client, verification_id="rpd_1"))
    assert seen[0].url.host == "api.cashfree.com"


def test_transient_failures_are_retried(config):
    client, seen = _client(config, httpx.ConnectTimeout("slow"), (500, {"code": "request_failed"}), (200, SUCCESS))
    delays = []

    async def sleep(seconds):
        delays.append(seconds)

    body = _run(bank.fetch_rpd_status(client, verification_id="rpd_1", retries=2, sleep=sleep))
    assert body["status"] == "SUCCESS" and len(seen) == 3 and delays == [0.5, 1.0]


def test_timeout_gives_up_after_the_last_retry(config):
    client, seen = _client(config, *[httpx.ReadTimeout("slow")] * 3)
    with pytest.raises(CashfreeAPIError) as caught:
        _run(bank.fetch_rpd_status(client, verification_id="rpd_1", retries=2, sleep=_no_sleep))
    assert len(seen) == 3
    assert (bank.map_status_error(caught.value).status_code, bank.map_status_error(caught.value).message_key) == (
        504, "verification.provider_timeout")


@pytest.mark.parametrize("status,body,expected", [
    (401, {"type": "authentication_error", "code": "authentication_failed"}, (503, "verification.provider_unavailable")),
    (403, {"type": "authentication_error", "code": "ip_validation_failed"}, (503, "verification.provider_unavailable")),
    (400, {"type": "validation_error", "code": "x-client-secret_value_invalid"}, (503, "verification.provider_unavailable")),
    (400, {"type": "validation_error", "code": "invalid_request"}, (404, "verification.not_found")),
])
def test_client_errors_are_not_retried(config, status, body, expected):
    client, seen = _client(config, (status, body))
    with pytest.raises(CashfreeAPIError) as caught:
        _run(bank.fetch_rpd_status(client, verification_id="rpd_1", retries=2, sleep=_no_sleep))
    error = bank.map_status_error(caught.value)
    assert len(seen) == 1 and (error.status_code, error.message_key) == expected


def test_rate_limit_is_retried_then_reported(config):
    client, seen = _client(config, *[(429, {"type": "rate_limit_error", "code": "too_many_requests_per_ip"})] * 2)
    with pytest.raises(CashfreeAPIError) as caught:
        _run(bank.fetch_rpd_status(client, verification_id="rpd_1", retries=1, sleep=_no_sleep))
    assert len(seen) == 2 and bank.map_status_error(caught.value).status_code == 429


def test_a_success_response_is_parsed():
    result = bank.parse_status(SUCCESS)
    assert (result.status, result.reversal_status, result.bank_account, result.ifsc) == (
        "SUCCESS", "PENDING", "26291800001191", "YESB0000262")
    assert result.added_on == datetime(2023, 6, 27, 12, 34, 47, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    assert result.name_match_result == "GOOD_PARTIAL_MATCH" and result.account_type == "SAVINGS"
    assert result.unknown == ()


def test_a_created_response_has_no_bank_details():
    result = bank.parse_status({"verification_id": "rpd_1", "ref_id": "213265", "status": "CREATED",
                                "added_on": "2023-11-08T14:24:30+05:30", "account_type": ""})
    assert (result.status, result.bank_account, result.account_type, result.ref_id) == ("CREATED", None, None, "213265")


def test_unexpected_values_are_flagged_not_stored():
    result = bank.parse_status({"status": "PAID", "reversal_status": "DONE", "bank_account": "12 34",
                                "processed_on": "2023-11-09T14:01:06+05:3", "ifsc": "BAD"})
    assert (result.status, result.reversal_status, result.bank_account, result.processed_on, result.ifsc) == (
        None, None, None, None, None)
    assert set(result.unknown) == {"status", "reversal_status", "bank_account"}


def test_a_non_object_body_is_rejected():
    with pytest.raises(ValueError):
        bank.parse_status(["SUCCESS"])


@pytest.mark.parametrize("status,reversal,final", [
    ("CREATED", None, False), ("SUCCESS", None, False), ("SUCCESS", "PENDING", False),
    ("SUCCESS", "TRANSFER_INITIATED", False), ("SUCCESS", "TRANSFER_SUCCESS", True),
    ("SUCCESS", "FAILED", True), ("FAILURE", None, True), ("EXPIRED", None, True),
])
def test_final_states(status, reversal, final):
    assert bank.is_final(BankVerification(status=status, reversal_status=reversal)) is final


def test_badges_have_labels_and_tones():
    data = bank.bank_verification_data(BankVerification(
        verification_id="rpd_1", status="SUCCESS", reversal_status="PENDING", environment="sandbox"))
    assert data["status_display"] == {"value": "SUCCESS", "label": "Verified", "tone": "success"}
    assert data["reversal_display"] == {"value": "PENDING", "label": "Refund pending", "tone": "warning"}


QR = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
CREATE = {"verification_id": "rpd_1", "ref_id": 100173, "valid_upto": "2023-11-08 09:32:52",
          "upi_link": "upi://pay?pa=yespay.cpisprod01@yesbankltd&pn=Cashfree&am=1.00&cu=INR&tr=100173",
          "gpay": "tez://upi/pay?pa=x@y&am=1.00", "phonepe": "phonepe://pay?pa=x@y&am=1.00",
          "paytm": "paytmmp://pay?pa=x@y&am=1.00", "bhim": "bhim://upi://pay?pa=x@y", "qr_code": QR}
NOW = datetime(2023, 11, 8, 4, 0, tzinfo=timezone.utc)


def test_create_response_keeps_only_known_links():
    links = bank.parse_create({**CREATE, "gpay": "javascript:alert(1)", "url": "http://insecure.example"},
                              verification_id="rpd_1", now=NOW)
    assert links.ref_id == "100173"
    assert set(links.links) == {"upi_link", "phonepe", "paytm", "bhim", "qr_code"}


def test_create_validity_is_ist_and_never_beyond_ten_minutes():
    links = bank.parse_create(CREATE, verification_id="rpd_1", now=datetime(2023, 11, 8, 3, 55, tzinfo=timezone.utc))
    assert links.valid_until == datetime(2023, 11, 8, 4, 2, 52, tzinfo=timezone.utc)
    far = bank.parse_create({**CREATE, "valid_upto": "2030-01-01 00:00:00"}, verification_id="rpd_1", now=NOW)
    assert far.valid_until == NOW + bank.LINK_VALIDITY
    missing = bank.parse_create({**CREATE, "valid_upto": None}, verification_id="rpd_1", now=NOW)
    assert missing.valid_until == NOW + bank.LINK_VALIDITY


@pytest.mark.parametrize("body", [
    {**CREATE, "verification_id": "rpd_other"},
    {"verification_id": "rpd_1", "qr_code": "not base64!"},
    ["not", "an", "object"],
])
def test_unusable_create_responses_are_rejected(body):
    with pytest.raises(ValueError):
        bank.parse_create(body, verification_id="rpd_1", now=NOW)


def test_create_is_sent_once_with_the_pan_name(config):
    client, seen = _client(config, (500, {"code": "api_error"}))
    record = BankVerification(verification_id="rpd_1")
    with pytest.raises(CashfreeAPIError):
        _run(bank.create_rpd_request(client, bank.create_payload(record, name="JOHN DOE")))
    assert len(seen) == 1  # never retried
    assert seen[0].method == "POST" and seen[0].url.path == "/verification/reverse-penny-drop"
    assert seen[0].read() == b'{"verification_id":"rpd_1","name":"JOHN DOE"}'


def test_low_balance_is_our_problem():
    error = bank.map_create_error(CashfreeAPIError(422, "validation_error", "insufficient_balance"))
    assert (error.status_code, error.message_key) == (503, "verification.provider_unavailable")
