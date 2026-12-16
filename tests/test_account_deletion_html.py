from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from jinja2 import UndefinedError

from app.core.localization import translate
from app.schemas.account_deletion_otp import SendDeletionOTPData
from app.services import account_deletion_email_service as emails
from app.services import account_deletion_otp_service as otp
from app.services.account_deletion_otp_store import (
    AccountDeletionOTPStore, OTPStorageUnavailableError,
)


@pytest.mark.parametrize("language", ["en", "ml", "hi", "kn", "ta", "te"])
@pytest.mark.parametrize("kind", ["otp", "request", "completed", "recovered"])
def test_branded_alternatives(language, kind):
    if kind == "otp":
        message = emails.render_otp_email("000012", language)
        for part in (message.body, message.html_body):
            assert part.count("000012") == 1
            assert translate("email.account_deletion.otp.security_message", language) in part
        assert "000012" not in message.subject
        assert "000012" not in repr(message)
    else:
        deadline = datetime(2027, 1, 1, 1, 0, 0, 123456,
                            tzinfo=timezone(timedelta(hours=5, minutes=30)))
        message = emails.render_account_deletion_email(kind, language, recovery_deadline=deadline)
        for part in (message.body, message.html_body):
            assert ("2026-12-31 19:30:00.123456 UTC" in part) == (kind == "request")
    assert message.subject == translate(f"email.account_deletion.{kind}.subject", language)
    assert message.subject in message.html_body
    assert f'lang="{language}"' in message.html_body
    assert "emotalker-logo-horizontal-dark.svg" in message.html_body
    assert "<html" not in message.body
    assert "{{" not in message.html_body


@pytest.mark.parametrize("ms,expiry,resend", [
    (300000, 300, 60), (274321, 274, 35), (240000, 240, 0), (1000, 1, 0),
])
def test_remaining_times(ms, expiry, resend):
    data = SendDeletionOTPData.from_remaining_ms(ms)
    assert (data.expires_in, data.resend_after) == (expiry, resend)


@pytest.mark.parametrize("invalid", ["12345", "1234567", "１２３４５６", "<code>", 123456])
def test_invalid_code_rejected(invalid):
    with pytest.raises(emails.AccountDeletionEmailError):
        emails.render_otp_email(invalid, "en")


def test_escape_and_strict_variables(monkeypatch):
    monkeypatch.setattr(emails, "translate", lambda *_: "<script>alert(1)</script>")
    message = emails.render_otp_email("012345", "unsupported")
    assert message.language == "en"
    assert "<script>" not in message.html_body
    assert "&lt;script&gt;" in message.html_body
    with pytest.raises(UndefinedError):
        emails._templates.get_template("account_deletion_otp.html").render()


@pytest.mark.parametrize("remaining", [274321, None, -1, 300001, True])
def test_delivery_and_activation(monkeypatch, remaining):
    user = SimpleNamespace(id=uuid4(), is_active=True, is_deletion_requested=False,
                           deleted_at=None, suspended_until=None, tokens_invalidated_at=None,
                           email="test@example.test", preferred_language="ml")
    redis = Mock()
    redis.eval.side_effect = [1, remaining, 1]
    mail = Mock()
    service = otp.AccountDeletionOTPService(
        store=AccountDeletionOTPStore(redis), secret=bytes(32), email_service=mail
    )
    monkeypatch.setattr(otp, "generate_otp", lambda: "000001")
    if remaining == 274321:
        assert service.send_otp(user=user, submitted_email=user.email) == remaining
    else:
        with pytest.raises(OTPStorageUnavailableError):
            service.send_otp(user=user, submitted_email=user.email)
        assert redis.eval.call_count == 3
    args = mail.send_email.call_args.kwargs
    assert "000001" in args["body"] and "000001" in args["html_body"]
    assert 'lang="ml"' in args["html_body"]
