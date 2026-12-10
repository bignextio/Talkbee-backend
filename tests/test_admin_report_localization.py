import json
from pathlib import Path

import pytest

from app.core.localization import translate


LOCALES_DIR = (
    Path(__file__).resolve().parents[1] / "app" / "locales"
)

SUPPORTED_LANGUAGES = ["en", "ml", "kn", "hi", "ta", "te"]

ADMIN_REPORT_MESSAGES = {
    "reports.report_not_found":
        "Report not found",

    "reports.invalid_status_transition":
        "Invalid report status transition",

    "reports.admin_list_success":
        "Reports retrieved successfully",

    "reports.admin_detail_success":
        "Report retrieved successfully",

    "reports.admin_update_success":
        "Report updated successfully",

    "reports.admin_retrieve_failed":
        "Unable to retrieve reports",

    "reports.admin_update_failed":
        "Unable to update the report",
}

SCRIPT_RANGES = {
    "ml": (0x0D00, 0x0D7F),
    "kn": (0x0C80, 0x0CFF),
    "hi": (0x0900, 0x097F),
    "ta": (0x0B80, 0x0BFF),
    "te": (0x0C00, 0x0C7F),
}


def reject_duplicate_keys(pairs):
    result = {}

    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate translation key: {key}")

        result[key] = value

    return result


def load_locale(language):
    path = LOCALES_DIR / f"{language}.json"

    return json.loads(
        path.read_text(encoding="utf-8"),
        object_pairs_hook=reject_duplicate_keys,
    )


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
def test_admin_report_translation_keys_exist(language):
    translations = load_locale(language)

    for key in ADMIN_REPORT_MESSAGES:
        assert key in translations, (
            f"Missing {key} in {language}.json"
        )

        value = translations[key]

        assert isinstance(value, str)
        assert value.strip()
        assert value != key
        assert "\ufffd" not in value
        assert "??" not in value


@pytest.mark.parametrize(
    "key, expected",
    list(ADMIN_REPORT_MESSAGES.items()),
)
def test_admin_report_english_translation(key, expected):
    assert translate(key, "en") == expected


@pytest.mark.parametrize("language", SUPPORTED_LANGUAGES)
@pytest.mark.parametrize("key", list(ADMIN_REPORT_MESSAGES))
def test_admin_report_runtime_translation(language, key):
    translations = load_locale(language)

    assert translate(key, language) == translations[key]


@pytest.mark.parametrize("language", list(SCRIPT_RANGES))
@pytest.mark.parametrize("key", list(ADMIN_REPORT_MESSAGES))
def test_admin_report_unicode_integrity(language, key):
    translations = load_locale(language)

    value = translations[key]
    lower, upper = SCRIPT_RANGES[language]

    assert not value.isascii()
    assert "\ufffd" not in value
    assert "??" not in value

    assert any(
        lower <= ord(character) <= upper
        for character in value
    ), f"Invalid Unicode script for {language}: {key}"


@pytest.mark.parametrize("language", list(SCRIPT_RANGES))
@pytest.mark.parametrize("key", list(ADMIN_REPORT_MESSAGES))
def test_admin_report_translation_is_not_english(language, key):
    assert translate(key, language) != translate(key, "en")


@pytest.mark.parametrize("key", list(ADMIN_REPORT_MESSAGES))
def test_admin_report_unsupported_language_fallback(key):
    assert translate(key, "xx") == translate(key, "en")