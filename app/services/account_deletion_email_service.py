"""Render and deliver localized account deletion emails."""

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import StrEnum
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined

from app.core.localization import detect_language, translate
from app.services.email_service import EmailService


class AccountDeletionEmailType(StrEnum):
    REQUEST = "request"
    REMINDER = "reminder"
    FINAL_REMINDER = "final_reminder"
    COMPLETED = "completed"
    RECOVERED = "recovered"


class AccountDeletionEmailError(ValueError):
    """Invalid account deletion email details."""


DEADLINE_EMAIL_TYPES = frozenset({
    AccountDeletionEmailType.REQUEST,
    AccountDeletionEmailType.REMINDER,
    AccountDeletionEmailType.FINAL_REMINDER,
})


@dataclass(frozen=True)
class AccountDeletionEmail:
    subject: str
    body: str = field(repr=False)
    language: str
    html_body: str | None = field(default=None, repr=False)


_templates = Environment(
    loader=FileSystemLoader(Path(__file__).resolve().parents[1] / "templates" / "emails"),
    autoescape=True,
    undefined=StrictUndefined,
)


def _copy(language: str, kind: str, *fields: str) -> dict[str, str]:
    result = {}
    for field in fields:
        key = f"email.account_deletion.{kind}.{field}"
        value = translate(key, language)
        if not value.strip() or value == key:
            raise AccountDeletionEmailError("Missing email translation.")
        result[field] = value
    return result


def render_otp_email(otp: str, language: str | None) -> AccountDeletionEmail:
    if not isinstance(otp, str) or len(otp) != 6 or not otp.isascii() or not otp.isdigit():
        raise AccountDeletionEmailError("Invalid verification code.")
    language = detect_language(language)
    copy = _copy(language, "otp", "subject", "introduction", "code_label",
                 "expiry_message", "security_message", "ignore_message")
    body = "\n\n".join([
        copy["introduction"], f"{copy['code_label']}: {otp}",
        copy["expiry_message"], copy["security_message"], copy["ignore_message"],
    ])
    html = _templates.get_template("account_deletion_otp.html").render(
        language=language, otp=otp, **copy
    )
    return AccountDeletionEmail(copy["subject"], body, language, html)


_MONTHS = (
    "January", "February", "March", "April", "May", "June", "July",
    "August", "September", "October", "November", "December",
)


def format_recovery_deadline(
    deadline: datetime,
) -> str:
    """Format a timezone-aware recovery deadline in UTC."""

    if not isinstance(deadline, datetime):
        raise AccountDeletionEmailError(
            "A recovery deadline is required."
        )

    if (
        deadline.tzinfo is None
        or deadline.utcoffset() is None
    ):
        raise AccountDeletionEmailError(
            "Recovery deadline must include a timezone."
        )

    utc = deadline.astimezone(timezone.utc)
    hour = utc.hour % 12 or 12
    period = "AM" if utc.hour < 12 else "PM"
    # Built by hand so the server locale cannot change the output.
    return (
        f"{utc.day} {_MONTHS[utc.month - 1]} {utc.year}, "
        f"{hour}:{utc.minute:02d} {period} UTC"
    )


def render_account_deletion_email(
    email_type: AccountDeletionEmailType | str,
    language: str | None = "en",
    *,
    recovery_deadline: datetime | None = None,
) -> AccountDeletionEmail:
    """Render localized text and the corresponding branded HTML when available."""

    try:
        email_type = AccountDeletionEmailType(email_type)
    except (ValueError, TypeError):
        raise AccountDeletionEmailError(
            "Unsupported account deletion email type."
        ) from None

    resolved_language = detect_language(language)

    prefix = f"email.account_deletion.{email_type.value}"

    subject_key = f"{prefix}.subject"
    body_key = f"{prefix}.body"

    subject = translate(
        subject_key,
        resolved_language,
    )

    if email_type in DEADLINE_EMAIL_TYPES:
        deadline = format_recovery_deadline(
            recovery_deadline
        )

        body = translate(
            body_key,
            resolved_language,
            deadline=deadline,
        )

        if deadline not in body:
            raise AccountDeletionEmailError(
                "Email template is missing the deadline."
            )
    else:
        body = translate(
            body_key,
            resolved_language,
        )

    if (
        not subject.strip()
        or not body.strip()
        or subject == subject_key
        or body == body_key
        or "{" in body
        or "}" in body
    ):
        raise AccountDeletionEmailError(
            "Account deletion email template is invalid."
        )

    html = None
    if email_type == AccountDeletionEmailType.REQUEST:
        html = _templates.get_template("account_deletion_requested.html").render(
            language=resolved_language, subject=subject, recovery_deadline=deadline,
            **_copy(resolved_language, "request", "introduction", "deadline_label",
                    "recovery_message", "instructions"),
        )
    elif email_type in (AccountDeletionEmailType.RECOVERED, AccountDeletionEmailType.COMPLETED):
        field = "instructions" if email_type == AccountDeletionEmailType.RECOVERED else "closing_message"
        html = _templates.get_template(f"account_deletion_{email_type.value}.html").render(
            language=resolved_language, subject=subject, status_message=subject,
            introduction=body, **_copy(resolved_language, email_type.value, field),
        )

    return AccountDeletionEmail(
        html_body=html,
        subject=subject,
        body=body,
        language=resolved_language,
    )


def send_account_deletion_email(
    recipient: str,
    email_type: AccountDeletionEmailType | str,
    language: str | None = "en",
    *,
    recovery_deadline: datetime | None = None,
    email_service: EmailService | None = None,
    idempotency_key: str | None = None,
) -> None:
    """Render and deliver an account deletion notification."""

    message = render_account_deletion_email(
        email_type=email_type,
        language=language,
        recovery_deadline=recovery_deadline,
    )

    service = (
        email_service
        if email_service is not None
        else EmailService()
    )

    email_options = {}

    if idempotency_key is not None:
        email_options["idempotency_key"] = idempotency_key

    service.send_email(
        recipient=recipient,
        subject=message.subject,
        body=message.body,
        html_body=message.html_body,
        **email_options,
    )
