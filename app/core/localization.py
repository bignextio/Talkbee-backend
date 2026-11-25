SUPPORTED_LANGUAGES = {"en", "ml", "kn", "hi", "ta", "te"}
DEFAULT_LANGUAGE = "en"


from fastapi import Header
def detect_language(accept_language: str | None) -> str:
    """Select a supported language from the Accept-Language header."""

    if not accept_language:
        return DEFAULT_LANGUAGE

    preferences = []

    for item in accept_language.split(","):
        parts = item.strip().split(";")
        language = parts[0].strip().lower().split("-")[0]

        quality = 1.0

        for parameter in parts[1:]:
            parameter = parameter.strip()

            if parameter.startswith("q="):
                try:
                    quality = float(parameter[2:])
                except ValueError:
                    quality = 0.0

        if 0 < quality <= 1 and language in SUPPORTED_LANGUAGES:
            preferences.append((language, quality))

    if preferences:
        preferences.sort(key=lambda item: item[1], reverse=True)
        return preferences[0][0]

    return DEFAULT_LANGUAGE


import json
from pathlib import Path


LOCALES_DIR = Path(__file__).resolve().parent.parent / "locales"


def translate(key: str, language: str = "en") -> str:
    """Return a translated message, falling back to English."""

    language = detect_language(language)

    # Read the English translations.
    with open(
        LOCALES_DIR / "en.json",
        encoding="utf-8",
    ) as file:
        english_messages = json.load(file)

    # Return the English message if the requested key is missing.
    english_message = english_messages.get(key, key)

    if language == "en":
        return english_message

    # Read the requested language's translations.
    with open(
        LOCALES_DIR / f"{language}.json",
        encoding="utf-8",
    ) as file:
        translated_messages = json.load(file)

    # Fall back to English if the translation is missing.
    return translated_messages.get(key) or english_message

def get_request_language(
    accept_language: str | None = Header(
        default=None,
        alias="Accept-Language",
        examples=["ml"],
        description=(
            "Preferred language for API response messages. "
            "Supported languages: English (en), Malayalam (ml), "
            "Kannada (kn), Hindi (hi), Tamil (ta), and Telugu (te). "
            "Supports regional language codes and quality values. "
            "Defaults to English when no supported language is provided."
        ),
    ),
) -> str:
    """Get the preferred language from the HTTP request."""
    return detect_language(accept_language)
