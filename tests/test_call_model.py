"""Unit tests for call schema metadata and application validations."""

from decimal import Decimal
from uuid import uuid4

import pytest

from app.core.call_validation import (
    CallValidationError,
    validate_call_status_transition,
    validate_caller_host_identity,
)
from app.models import Call, Host, User


def test_valid_call_can_be_constructed():
    caller_id = uuid4()
    host_id = uuid4()
    call = Call(
        caller_id=caller_id,
        host_id=host_id,
        room_name="room-123",
        call_type="audio",
        status="initiated",
        coins_per_minute=25,
        host_earnings=Decimal("0.00"),
    )
    assert call.caller_id == caller_id
    assert call.host_id == host_id
    assert call.room_name == "room-123"


def test_call_defaults_are_configured_on_model():
    columns = Call.__table__.c
    assert columns.id.default.arg is not None
    assert columns.id.server_default is not None
    assert columns.status.default.arg == "initiated"
    assert columns.duration_seconds.default.arg == 0
    assert columns.coins_charged.default.arg == 0
    assert columns.host_earnings.default.arg == Decimal("0.00")
    assert columns.created_at.server_default is not None
    assert columns.updated_at.onupdate is not None


def test_call_host_foreign_key_targets_hosts_table():
    host_fk = next(iter(Call.__table__.c.host_id.foreign_keys))
    caller_fk = next(iter(Call.__table__.c.caller_id.foreign_keys))
    assert host_fk.target_fullname == "hosts.id"
    assert caller_fk.target_fullname == "users.id"


def test_call_relationships_are_registered():
    assert "initiated_calls" in User.__mapper__.relationships
    assert "calls" in Host.__mapper__.relationships
    assert "caller" in Call.__mapper__.relationships
    assert "host" in Call.__mapper__.relationships


def test_room_name_constraint_and_required_indexes_are_named():
    constraints = {constraint.name for constraint in Call.__table__.constraints}
    indexes = {index.name for index in Call.__table__.indexes}
    assert "uq_calls_room_name" in constraints
    assert indexes == {
        "ix_calls_caller_id",
        "ix_calls_host_id",
        "ix_calls_status",
        "ix_calls_created_at",
        "ix_calls_caller_created",
        "ix_calls_host_created",
        "ix_calls_status_created",
    }


@pytest.mark.parametrize(
    ("current", "next_status"),
    [
        ("initiated", "ringing"),
        ("ringing", "accepted"),
        ("accepted", "ended"),
        ("ringing", "rejected"),
        ("ringing", "cancelled"),
        ("ringing", "failed"),
        ("accepted", "failed"),
    ],
)
def test_allowed_status_transitions(current, next_status):
    assert validate_call_status_transition(current, next_status) == next_status
    call = Call(status=current)
    call.status = next_status
    assert call.status == next_status


@pytest.mark.parametrize(
    ("current", "next_status"),
    [
        ("rejected", "accepted"),
        ("cancelled", "accepted"),
        ("ended", "ringing"),
        ("failed", "accepted"),
        ("accepted", "ringing"),
        ("initiated", "accepted"),
    ],
)
def test_invalid_status_transitions_are_rejected(current, next_status):
    with pytest.raises(CallValidationError, match="cannot transition"):
        validate_call_status_transition(current, next_status)
    call = Call(status=current)
    with pytest.raises(CallValidationError):
        call.status = next_status


def test_invalid_status_and_call_values_are_rejected():
    with pytest.raises(CallValidationError, match="Invalid call status"):
        Call(status="unknown")
    with pytest.raises(CallValidationError, match="call_type"):
        Call(call_type="text")
    with pytest.raises(CallValidationError, match="duration_seconds"):
        Call(duration_seconds=-1)
    with pytest.raises(CallValidationError, match="coins_per_minute"):
        Call(coins_per_minute=0)
    with pytest.raises(CallValidationError, match="coins_charged"):
        Call(coins_charged=-1)
    with pytest.raises(CallValidationError, match="host_earnings"):
        Call(host_earnings=Decimal("-0.01"))


def test_unflushed_status_assignments_cannot_skip_a_lifecycle_state():
    call = Call(status="initiated")
    call.status = "ringing"
    with pytest.raises(CallValidationError, match="cannot transition"):
        call.status = "accepted"


def test_caller_cannot_call_their_own_host_profile():
    user_id = uuid4()
    with pytest.raises(CallValidationError, match="own host profile"):
        validate_caller_host_identity(user_id, user_id)
    validate_caller_host_identity(user_id, uuid4())
