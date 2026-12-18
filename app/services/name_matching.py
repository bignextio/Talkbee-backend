"""Internal name matching shared by PAN and UPI verification.

Scores are advisory. They never approve KYC on their own, and the
provider's own match result is stored separately.
"""

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

EXACT_MATCH = "EXACT_MATCH"
MATCH = "MATCH"
PARTIAL_MATCH = "PARTIAL_MATCH"
NO_MATCH = "NO_MATCH"
UNAVAILABLE = "UNAVAILABLE"

PARTIAL_MATCH_FLOOR = 50

# Honorifics that banks and the ITD often prepend or that users type.
_TITLES = frozenset({"MR", "MRS", "MS", "MISS", "DR", "SHRI", "SMT", "KUM", "SRI", "M/S"})


@dataclass(frozen=True)
class NameMatch:
    customer_name: str | None
    registered_name: str | None
    match_score: int | None
    match_result: str

    def as_dict(self) -> dict:
        return {
            "customer_name": self.customer_name,
            "registered_name": self.registered_name,
            "match_score": self.match_score,
            "match_result": self.match_result,
        }


def normalize_name(value: str | None) -> list[str]:
    if not value:
        return []
    text = unicodedata.normalize("NFKD", value)
    text = "".join(c for c in text if not unicodedata.combining(c)).upper()
    text = re.sub(r"[^A-Z\s]", " ", text.replace("M/S", " "))
    return [token for token in text.split() if token not in _TITLES]


def _token_score(left: list[str], right: list[str]) -> float:
    """Fraction of the shorter name's tokens found in the longer one.

    A single letter matches a full token with the same initial, so
    "J SNOW" fits "JOHN SNOW". Order does not matter.
    """

    short, long_ = (left, right) if len(left) <= len(right) else (right, left)
    remaining = list(long_)
    matched = 0.0
    for token in short:
        if token in remaining:
            remaining.remove(token)
            matched += 1
            continue
        if len(token) == 1:
            initial = next((t for t in remaining if t[0] == token), None)
            if initial is not None:
                remaining.remove(initial)
                matched += 0.8
                continue
        close = max(
            ((SequenceMatcher(None, token, t).ratio(), t) for t in remaining if len(t) > 1),
            default=(0.0, None),
        )
        if close[0] >= 0.85:
            remaining.remove(close[1])
            matched += close[0]
    coverage = matched / len(short)
    # Extra middle names cost a little; missing surnames cost a lot (via coverage).
    length_penalty = 0.05 * (len(long_) - len(short))
    return max(0.0, coverage - length_penalty)


def match_names(
    customer_name: str | None,
    registered_name: str | None,
    *,
    threshold: int,
) -> NameMatch:
    left = normalize_name(customer_name)
    right = normalize_name(registered_name)
    if not left or not right:
        return NameMatch(customer_name, registered_name, None, UNAVAILABLE)
    if left == right:
        return NameMatch(customer_name, registered_name, 100, EXACT_MATCH)

    ordered = SequenceMatcher(None, " ".join(left), " ".join(right)).ratio()
    unordered = SequenceMatcher(None, " ".join(sorted(left)), " ".join(sorted(right))).ratio()
    score = round(100 * max(ordered, unordered, _token_score(left, right)))
    score = min(score, 99)  # 100 is reserved for an exact normalized match

    if score >= threshold:
        result = MATCH
    elif score >= PARTIAL_MATCH_FLOOR:
        result = PARTIAL_MATCH
    else:
        result = NO_MATCH
    return NameMatch(customer_name, registered_name, score, result)
