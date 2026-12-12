"""Spoken-language catalog: seed data and helpers for the `languages` table."""

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.language import Language


# Initial rows of the `languages` table; migration 20261212_0002 inserts the
# same rows. Add or deactivate languages in the table, not here.
DEFAULT_LANGUAGES: tuple[dict[str, object], ...] = (
    {"code": "en", "name": "English", "native_name": "English", "sort_order": 10},
    {"code": "ml", "name": "Malayalam", "native_name": "മലയാളം", "sort_order": 20},
    {"code": "kn", "name": "Kannada", "native_name": "ಕನ್ನಡ", "sort_order": 30},
    {"code": "hi", "name": "Hindi", "native_name": "हिन्दी", "sort_order": 40},
    {"code": "ta", "name": "Tamil", "native_name": "தமிழ்", "sort_order": 50},
    {"code": "te", "name": "Telugu", "native_name": "తెలుగు", "sort_order": 60},
)


def seed_languages(db: Session) -> int:
    """Insert any default language that is missing; existing rows are kept.

    Returns the number of rows added. The caller commits.
    """
    existing = set(db.scalars(select(Language.code)))
    added = [Language(**row) for row in DEFAULT_LANGUAGES if row["code"] not in existing]
    db.add_all(added)
    db.flush()
    return len(added)


def list_active_languages(db: Session) -> list[Language]:
    return list(db.scalars(
        select(Language)
        .where(Language.is_active.is_(True))
        .order_by(Language.sort_order, Language.code)
    ))


def active_language_codes(db: Session, codes: list[str]) -> set[str]:
    """The subset of `codes` that are active languages."""
    if not codes:
        return set()
    return set(db.scalars(
        select(Language.code).where(Language.code.in_(codes), Language.is_active.is_(True))
    ))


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
