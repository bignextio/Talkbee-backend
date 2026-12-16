import json
import re
from pathlib import Path
from string import Formatter

import pytest


LOCALE_DIR = (
    Path(__file__).resolve().parents[1]
    / "app"
    / "locales"
)

LANGUAGES = ("en", "ml", "hi", "kn", "ta", "te")

NATIVE_RANGES = {
    "ml": (0x0D00, 0x0D7F),
    "hi": (0x0900, 0x097F),
    "kn": (0x0C80, 0x0CFF),
    "ta": (0x0B80, 0x0BFF),
    "te": (0x0C00, 0x0C7F),
}

PREFIXES = (
    "account_deletion.",
    "email.account_deletion.",
)

MOJIBAKE_MARKERS = (
    "\u00e0\u00b4",
    "\u00e0\u00b5",
    "\u00e0\u00a4",
    "\u00e0\u00a5",
    "\u00e0\u00b2",
    "\u00e0\u00b3",
    "\u00e0\u00ae",
    "\u00e0\u00af",
    "\u00e0\u00b0",
    "\u00e0\u00b1",
)

REQUIRED_KEYS = {
    "account_deletion.otp_email_mismatch",
    "account_deletion.otp_rate_limited",
    "account_deletion.otp_invalid",
    "account_deletion.otp_sent",
    "account_deletion.otp_verified",
    "account_deletion.otp_authorization_invalid",
}

for email_type in (
    "request",
    "reminder",
    "final_reminder",
    "completed",
    "recovered",
):
    for field in ("subject", "body"):
        REQUIRED_KEYS.add(
            f"email.account_deletion.{email_type}.{field}"
        )


def reject_duplicate_keys(pairs):
    result = {}

    for key, value in pairs:
        assert key not in result, (
            f"Duplicate translation key: {key}"
        )

        result[key] = value

    return result


def load_locale(language):
    path = LOCALE_DIR / f"{language}.json"

    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=reject_duplicate_keys,
    )


def account_deletion_keys(data):
    return {
        key
        for key in data
        if key.startswith(PREFIXES)
    }


def placeholder_fields(value):
    return sorted(
        field
        for _, field, _, _ in Formatter().parse(value)
        if field is not None
    )


ENGLISH = load_locale("en")

TRANSLATION_KEYS = sorted(
    account_deletion_keys(ENGLISH)
)


@pytest.mark.parametrize("language", LANGUAGES)
def test_locale_file_is_valid_utf8_json(language):
    data = load_locale(language)

    assert isinstance(data, dict)
    assert data


@pytest.mark.parametrize("language", LANGUAGES)
def test_required_account_deletion_keys_exist(language):
    data = load_locale(language)

    assert REQUIRED_KEYS.issubset(data)


@pytest.mark.parametrize("language", LANGUAGES)
def test_account_deletion_key_parity(language):
    data = load_locale(language)

    assert account_deletion_keys(data) == set(
        TRANSLATION_KEYS
    )


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("key", TRANSLATION_KEYS)
def test_translation_is_not_empty(language, key):
    value = load_locale(language)[key]

    assert isinstance(value, str)
    assert value.strip()


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("key", TRANSLATION_KEYS)
def test_translation_has_no_encoding_corruption(
    language,
    key,
):
    value = load_locale(language)[key]

    assert not re.search(r"\?{2,}", value), (
        f"Question mark corruption: {language}/{key}"
    )

    assert "\ufffd" not in value, (
        f"Replacement character: {language}/{key}"
    )

    assert not any(
        marker in value
        for marker in MOJIBAKE_MARKERS
    ), f"Possible mojibake: {language}/{key}"


@pytest.mark.parametrize(
    "language",
    tuple(NATIVE_RANGES),
)
@pytest.mark.parametrize("key", TRANSLATION_KEYS)
def test_translation_contains_native_characters(
    language,
    key,
):
    value = load_locale(language)[key]

    start, end = NATIVE_RANGES[language]

    assert any(
        start <= ord(character) <= end
        for character in value
    ), f"Native text missing: {language}/{key}"


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize("key", TRANSLATION_KEYS)
def test_translation_placeholder_parity(
    language,
    key,
):
    value = load_locale(language)[key]

    assert placeholder_fields(value) == (
        placeholder_fields(ENGLISH[key])
    ), f"Placeholder mismatch: {language}/{key}"


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "email_type",
    ("request", "reminder", "final_reminder"),
)
def test_deadline_email_preserves_deadline(
    language,
    email_type,
):
    key = (
        f"email.account_deletion.{email_type}.body"
    )

    value = load_locale(language)[key]

    assert placeholder_fields(value) == ["deadline"]

    deadline = "2027-01-15 10:00:00 UTC"

    rendered = value.format(deadline=deadline)

    assert deadline in rendered
    assert "{deadline}" not in rendered


@pytest.mark.parametrize("language", LANGUAGES)
@pytest.mark.parametrize(
    "email_type",
    ("completed", "recovered"),
)
def test_non_deadline_email_has_no_placeholders(
    language,
    email_type,
):
    key = (
        f"email.account_deletion.{email_type}.body"
    )

    value = load_locale(language)[key]

    assert placeholder_fields(value) == []
