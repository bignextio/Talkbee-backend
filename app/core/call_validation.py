"""Application-level validation for call identity and lifecycle rules."""

from uuid import UUID


class CallValidationError(ValueError):
    """Raised when a call violates a business rule."""


ALLOWED_CALL_STATUSES = frozenset(
    {"initiated", "ringing", "accepted", "rejected", "ended", "failed", "cancelled"}
)

ALLOWED_STATUS_TRANSITIONS: dict[str, frozenset[str]] = {
    "initiated": frozenset({"ringing", "cancelled", "failed"}),
    "ringing": frozenset({"accepted", "rejected", "cancelled", "failed"}),
    "accepted": frozenset({"ended", "failed"}),
    "rejected": frozenset(),
    "ended": frozenset(),
    "failed": frozenset(),
    "cancelled": frozenset(),
}


def validate_call_status_transition(
    current_status: str | None,
    new_status: str,
) -> str:
    """Validate a status value and, when present, its lifecycle transition."""
    if new_status not in ALLOWED_CALL_STATUSES:
        raise CallValidationError(f"Invalid call status: {new_status!r}")
    if current_status is not None and new_status != current_status:
        allowed_next = ALLOWED_STATUS_TRANSITIONS.get(current_status)
        if allowed_next is None or new_status not in allowed_next:
            raise CallValidationError(
                f"Call status cannot transition from {current_status!r} "
                f"to {new_status!r}"
            )
    return new_status


def validate_caller_host_identity(
    caller_id: UUID | None,
    host_user_id: UUID | None,
) -> None:
    """Ensure a caller is not the TalkBee user behind the selected host."""
    if caller_id is not None and host_user_id is not None and caller_id == host_user_id:
        raise CallValidationError("A user cannot place a call to their own host profile")
