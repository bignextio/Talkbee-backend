"""Input validation and masking for PAN, UPI VPA and customer names.

Format checks only: a well-formed PAN or VPA is not proof that it exists.
"""

import re
import unicodedata

PAN_PATTERN = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")

# Cashfree accepts alphanumerics, ".", "-", "_" and "@" in a VPA. NPCI handles
# are a local part plus one "@handle"; 255 matches common VPA length limits.
VPA_MAX_LENGTH = 255
VPA_PATTERN = re.compile(r"^[A-Za-z0-9._-]{2,256}@[A-Za-z][A-Za-z0-9.-]{1,63}$")

# Cashfree's PAN "name" allows letters plus space, dot, hyphen, slash, ampersand.
NAME_MAX_LENGTH = 100
NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z .'&/-]*$")


class KycValidationError(ValueError):
    """Raised with a localization key describing the invalid field."""

    def __init__(self, message_key: str) -> None:
        super().__init__(message_key)
        self.message_key = message_key


def normalize_pan(value: object) -> str:
    if not isinstance(value, str):
        raise KycValidationError("verification.invalid_pan")
    pan = re.sub(r"\s+", "", value).upper()
    if not PAN_PATTERN.fullmatch(pan):
        raise KycValidationError("verification.invalid_pan")
    return pan


def normalize_vpa(value: object) -> str:
    if not isinstance(value, str):
        raise KycValidationError("verification.invalid_vpa")
    vpa = re.sub(r"\s+", "", value)
    if not vpa or len(vpa) > VPA_MAX_LENGTH or vpa.count("@") != 1:
        raise KycValidationError("verification.invalid_vpa")
    if not VPA_PATTERN.fullmatch(vpa):
        raise KycValidationError("verification.invalid_vpa")
    # Handles are case-insensitive; keep one canonical form for duplicate checks.
    return vpa.lower()


def normalize_customer_name(value: object) -> str:
    if not isinstance(value, str):
        raise KycValidationError("verification.invalid_name")
    name = unicodedata.normalize("NFKC", value)
    name = re.sub(r"\s+", " ", name).strip()
    if len(name) < 2 or len(name) > NAME_MAX_LENGTH or not NAME_PATTERN.fullmatch(name):
        raise KycValidationError("verification.invalid_name")
    return name


def mask_pan(pan: str | None) -> str | None:
    """ABCDE1234F -> XXXXXX234F."""

    if not pan or len(pan) < 4:
        return None
    return "X" * (len(pan) - 4) + pan[-4:]


def mask_account(number: str | None) -> str | None:
    if not number:
        return None
    digits = str(number)
    if len(digits) <= 4:
        return "X" * len(digits)
    return "X" * (len(digits) - 4) + digits[-4:]


def mask_vpa(vpa: str | None) -> str | None:
    """For logs only: jo***@upi."""

    if not vpa or "@" not in vpa:
        return None
    local, handle = vpa.split("@", 1)
    return f"{local[:2]}***@{handle}"
