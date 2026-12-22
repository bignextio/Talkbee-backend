"""Resend's answer is kept as a safe code, and rejected sends are not left 'unknown'."""

import json

import pytest

resend = pytest.importorskip("resend")
requests = pytest.importorskip("requests")

from pydantic import SecretStr  # noqa: E402
from requests.structures import CaseInsensitiveDict  # noqa: E402

from app.core.config import settings  # noqa: E402
from app.services import resend_email_provider as provider  # noqa: E402
from app.services.email_service import (  # noqa: E402
    EmailAttachment, EmailDeliveryError, EmailPermanentDeliveryError, EmailService, safe_detail,
)
from app.workers import wallet_invoice_email_worker as worker  # noqa: E402

PDF = b"%PDF-1.7\n" + b"x" * 2000 + b"\n%%EOF"


class _Reply:
    def __init__(self, code, body):
        self.status_code = code
        self.content = json.dumps(body).encode()
        self.headers = CaseInsensitiveDict({"content-type": "application/json"})


@pytest.fixture
def send(monkeypatch):
    monkeypatch.setattr(provider, "_check_provider_cooldown", lambda cooldown: None)
    monkeypatch.setattr(provider, "_record_provider_cooldown", lambda cooldown, seconds: None)
    for key, value in dict(EMAIL_PROVIDER="resend", RESEND_ENABLED=True,
                           RESEND_API_KEY=SecretStr("re_test_" + "x" * 30),
                           RESEND_FROM_EMAIL="no-reply@emotalker.com").items():
        monkeypatch.setattr(settings, key, value)
    seen = {}

    def go(reply=None, error=None):
        def request(self, method, url, **kwargs):
            seen.update(kwargs)
            if error:
                raise error
            return _Reply(*reply)

        monkeypatch.setattr(requests.Session, "request", request)
        return EmailService(settings).send_email(
            "buyer@example.com", "Payment successful", "text", html_body="<p>hi</p>",
            inline_logo=b"\x89PNG", inline_logo_cid="logo", idempotency_key="wallet-invoice-email:1",
            attachments=(EmailAttachment("EMT-26-27-0004.pdf", PDF),),
        )

    go.seen = seen
    return go


def test_accepted_email_returns_resend_id(send):
    assert send((200, {"id": "email_1"})) == "email_1"
    payload = send.seen["json"]
    assert [a["filename"] for a in payload["attachments"]] == ["emotalker-logo.png", "EMT-26-27-0004.pdf"]
    assert send.seen["headers"]["Idempotency-Key"] == "wallet-invoice-email:1"


@pytest.mark.parametrize("code,name", [(422, "invalid_attachment"), (413, "request_too_large"),
                                       (409, "concurrent_idempotent_requests"), (500, "application_error")])
def test_an_unrecognised_answer_stays_uncertain_but_named(send, code, name):
    with pytest.raises(EmailDeliveryError) as error:
        send((code, {"statusCode": code, "name": name, "message": "secret details buyer@example.com"}))
    assert type(error.value) is EmailDeliveryError
    assert error.value.detail == f"resend_{code}_{name}"
    assert "buyer" not in error.value.detail


def test_a_validation_rejection_is_permanent(send):
    with pytest.raises(EmailPermanentDeliveryError):
        send((422, {"statusCode": 422, "name": "validation_error", "message": "bad"}))


@pytest.mark.parametrize("exc,detail", [
    (requests.ConnectTimeout(), "resend_network_connecttimeout"),
    (requests.ReadTimeout(), "resend_network_readtimeout"),
    (requests.ConnectionError(), "resend_network_connectionerror"),
])
def test_network_errors_are_named(send, exc, detail):
    with pytest.raises(EmailDeliveryError) as error:
        send(error=exc)
    assert error.value.detail == detail


def test_detail_codes_fit_the_failure_code_column():
    assert safe_detail("resend_422_Invalid Attachment!") == "resend_422_invalid_attachment"
    assert len(safe_detail("x" * 200)) == 64
    assert safe_detail(None) is None and safe_detail("!!!") is None


def test_the_worker_stores_the_detail_and_retries_unsent_network_errors():
    assert worker._code(EmailDeliveryError("x", detail="resend_500_application_error")) == "resend_500_application_error"
    assert worker._code(RuntimeError("x")) == "runtimeerror"
    assert "resend_network_connecttimeout" in worker.UNSENT_NETWORK_CODES
    assert "resend_network_readtimeout" not in worker.UNSENT_NETWORK_CODES


def test_the_test_script_sees_resends_own_error(send, monkeypatch):
    from scripts import invoice_email_test as script

    monkeypatch.setattr(resend.Emails, "send", resend.Emails.send)  # undo the spy after the test
    captured = {}
    script._spy_on_resend(captured)
    with pytest.raises(EmailDeliveryError):
        send((422, {"statusCode": 422, "name": "invalid_attachment", "message": "Attachment is too big"}))
    raw = captured["error"]
    assert (str(raw.code), raw.error_type, raw.message) == ("422", "invalid_attachment", "Attachment is too big")
