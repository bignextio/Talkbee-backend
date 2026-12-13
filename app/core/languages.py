"""Catalog of languages a user can select as languages they speak."""

LANGUAGE_CATALOG: tuple[dict[str, str], ...] = (
    {"code": "en", "name": "English", "native_name": "English"},
    {"code": "ml", "name": "Malayalam", "native_name": "മലയാളം"},
    {"code": "kn", "name": "Kannada", "native_name": "ಕನ್ನಡ"},
    {"code": "hi", "name": "Hindi", "native_name": "हिन्दी"},
    {"code": "ta", "name": "Tamil", "native_name": "தமிழ்"},
    {"code": "te", "name": "Telugu", "native_name": "తెలుగు"},
)

SELECTABLE_LANGUAGE_CODES = frozenset(item["code"] for item in LANGUAGE_CATALOG)


def normalize_language_codes(codes: list[str]) -> list[str]:
    """Lower-case and trim codes, dropping blanks and duplicates while keeping order."""
    seen: set[str] = set()
    normalized: list[str] = []
    for code in codes:
        value = code.strip().lower()
        if value and value not in seen:
            seen.add(value)
            normalized.append(value)
    return normalized
