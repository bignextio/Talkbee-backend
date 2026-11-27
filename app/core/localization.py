import json
from functools import lru_cache
from pathlib import Path

from fastapi import Header, WebSocket


SUPPORTED_LANGUAGES = {"en", "ml", "kn", "hi", "ta", "te"}
DEFAULT_LANGUAGE = "en"

LOCALES_DIR = Path(__file__).resolve().parent.parent / "locales"


# Translate dynamic values only for explicitly configured messages.
DYNAMIC_MESSAGE_PARAMS = {
    "presence.operation_not_owned": {
        "operation": "presence.operation",
    },
    "presence.invalid_call_state": {
        "status": "call.status",
    },
    "call.media_not_supported": {
        "call_type": "call.media",
    },
    "call.invalid_end_state": {
        "status": "call.status",
    },
}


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
        preferences.sort(
            key=lambda item: item[1],
            reverse=True,
        )
        return preferences[0][0]

    return DEFAULT_LANGUAGE


@lru_cache(maxsize=len(SUPPORTED_LANGUAGES))
def load_translations(language: str) -> dict[str, str]:
    """Load and cache a language translation file."""

    with open(
        LOCALES_DIR / f"{language}.json",
        encoding="utf-8",
    ) as file:
        return json.load(file)


def translate_dynamic_value(
    namespace: str,
    value: str,
    language: str = DEFAULT_LANGUAGE,
) -> str:
    """Translate a known dynamic value without changing its source."""

    language = detect_language(language)

    normalized_value = value.strip().lower().replace(" ", "_")
    key = f"{namespace}.{normalized_value}"

    translated_messages = load_translations(language)
    english_messages = load_translations(DEFAULT_LANGUAGE)

    return (
        translated_messages.get(key)
        or english_messages.get(key)
        or value
    )


def localize_message_params(
    message_key: str,
    language: str,
    params: dict,
) -> dict:
    """Localize configured parameters without modifying the original data."""

    localized_params = params.copy()

    configured_params = DYNAMIC_MESSAGE_PARAMS.get(
        message_key,
        {},
    )

    for param_name, namespace in configured_params.items():
        value = localized_params.get(param_name)

        if isinstance(value, str):
            localized_params[param_name] = translate_dynamic_value(
                namespace=namespace,
                value=value,
                language=language,
            )

    return localized_params


def translate(
    key: str,
    language: str = DEFAULT_LANGUAGE,
    **params,
) -> str:
    """Translate a message with English fallback and optional parameters."""

    language = detect_language(language)

    english_messages = load_translations(DEFAULT_LANGUAGE)
    english_message = english_messages.get(key, key)

    translated_messages = load_translations(language)

    message = translated_messages.get(key) or english_message

    if params:
        localized_params = localize_message_params(
            message_key=key,
            language=language,
            params=params,
        )

        message = message.format(**localized_params)

    return message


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


def get_websocket_language(websocket: WebSocket) -> str:
    """
    Determine the preferred language for a WebSocket connection.

    Priority:
    1. Supported language from the query parameter.
    2. Accept-Language header.
    3. Default language (English).
    """

    query_language = websocket.query_params.get("language")

    if query_language:
        normalized_language = (
            query_language.strip().lower().split("-")[0]
        )

        if normalized_language in SUPPORTED_LANGUAGES:
            return normalized_language

    return detect_language(
        websocket.headers.get("Accept-Language")
    )