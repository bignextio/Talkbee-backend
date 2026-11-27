"""Audio and video call session model."""

import uuid
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    BigInteger,
    Integer,
    Numeric,
    String,
    UniqueConstraint,
    event,
    func,
    inspect,
    text,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, Session, mapped_column, relationship, validates

from app.core.call_validation import (
    CallValidationError,
    validate_call_status_transition,
    validate_caller_host_identity,
)
from app.core.database import Base

if TYPE_CHECKING:
    from app.models.host import Host
    from app.models.user import User


class Call(Base):
    """A billed call between a registered user and a registered host."""

    __tablename__ = "calls"
    __table_args__ = (
        UniqueConstraint("room_name", name="uq_calls_room_name"),
        CheckConstraint(
            "call_type IN ('audio', 'video')", name="ck_calls_call_type"
        ),
        CheckConstraint(
            "status IN ('initiated', 'ringing', 'accepted', 'rejected', "
            "'ended', 'failed', 'cancelled')",
            name="ck_calls_status",
        ),
        CheckConstraint("duration_seconds >= 0", name="ck_calls_duration_nonnegative"),
        CheckConstraint("coins_per_minute > 0", name="ck_calls_coins_per_minute_positive"),
        CheckConstraint("coins_charged >= 0", name="ck_calls_coins_charged_nonnegative"),
        CheckConstraint("host_earnings_coins >= 0", name="ck_calls_host_earnings_coins_nonnegative"),
        CheckConstraint("platform_revenue_coins >= 0", name="ck_calls_platform_revenue_coins_nonnegative"),
        CheckConstraint("coins_charged = host_earnings_coins + platform_revenue_coins", name="ck_calls_coin_split_balanced"),
        CheckConstraint("host_earnings >= 0", name="ck_calls_host_earnings_nonnegative"),
        Index("ix_calls_caller_id", "caller_id"),
        Index("ix_calls_host_id", "host_id"),
        Index("ix_calls_status", "status"),
        Index("ix_calls_created_at", "created_at"),
        Index("ix_calls_caller_created", "caller_id", "created_at"),
        Index("ix_calls_host_created", "host_id", "created_at"),
        Index("ix_calls_status_created", "status", "created_at"),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    caller_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("users.id", name="fk_calls_caller_id_users"),
        nullable=False,
    )
    host_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("hosts.id", name="fk_calls_host_id_hosts"),
        nullable=False,
    )
    room_name: Mapped[str] = mapped_column(String(255), nullable=False)
    call_type: Mapped[str] = mapped_column(String(20), nullable=False)
    status: Mapped[str] = mapped_column(
        String(30),
        nullable=False,
        default="initiated",
        server_default=text("'initiated'"),
    )
    started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    answered_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    ended_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    connected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    caller_joined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    host_joined_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    livekit_room_sid: Mapped[str | None] = mapped_column(String(255), nullable=True)
    livekit_room_created_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    livekit_room_finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    caller_session_sid: Mapped[str | None] = mapped_column(String(255), nullable=True)
    host_session_sid: Mapped[str | None] = mapped_column(String(255), nullable=True)
    caller_session_joined_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    host_session_joined_ms: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    caller_reconnect_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    host_reconnect_deadline: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_billed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    billing_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    termination_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    termination_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    termination_completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    failure_reason: Mapped[str | None] = mapped_column(String(100), nullable=True)
    rejected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    duration_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=text("0")
    )
    coins_per_minute: Mapped[int] = mapped_column(Integer, nullable=False)
    coins_charged: Mapped[int] = mapped_column(
        BigInteger, nullable=False, default=0, server_default=text("0")
    )
    host_earnings_coins: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    platform_revenue_coins: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default=text("0"))
    host_earnings: Mapped[Decimal] = mapped_column(
        Numeric(12, 2),
        nullable=False,
        default=Decimal("0.00"),
        server_default=text("0.00"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    caller: Mapped["User"] = relationship(
        "User",
        foreign_keys=[caller_id],
        back_populates="initiated_calls",
    )
    host: Mapped["Host"] = relationship(
        "Host",
        foreign_keys=[host_id],
        back_populates="calls",
    )

    @validates("status")
    def validate_status(self, _key: str, value: str) -> str:
        """Reject an invalid value or lifecycle transition in ORM use."""
        history = inspect(self).attrs.status.history
        if "_call_status_origin" in self.__dict__:
            current = self.__dict__["_call_status_origin"]
        elif history.deleted:
            current = history.deleted[0]
        else:
            current = self.__dict__.get("status")

        validated = validate_call_status_transition(current, value)
        self.__dict__.setdefault(
            "_call_status_origin", current if current is not None else value
        )
        return validated

    @validates("call_type")
    def validate_call_type(self, _key: str, value: str) -> str:
        if value not in {"audio", "video"}:
            raise CallValidationError("call_type must be 'audio' or 'video'")
        return value

    @validates("duration_seconds", "coins_charged", "coins_per_minute")
    def validate_nonnegative_integers(self, key: str, value: int) -> int:
        if isinstance(value, bool) or not isinstance(value, int):
            raise CallValidationError(f"{key} must be an integer")
        if key == "coins_per_minute" and value <= 0:
            raise CallValidationError("coins_per_minute must be greater than zero")
        if key != "coins_per_minute" and value < 0:
            raise CallValidationError(f"{key} cannot be negative")
        return value

    @validates("host_earnings")
    def validate_host_earnings(self, _key: str, value: Decimal) -> Decimal:
        try:
            amount = Decimal(str(value))
        except (InvalidOperation, ValueError) as exc:
            raise CallValidationError("host_earnings must be a decimal amount") from exc
        if not amount.is_finite() or amount < 0:
            raise CallValidationError("host_earnings cannot be negative or non-finite")
        return amount


@event.listens_for(Session, "before_flush")
def validate_call_host_identity(
    session: Session,
    _flush_context: object,
    _instances: object,
) -> None:
    """Enforce that callers are not the TalkBee users behind their host profiles."""
    from app.models.host import Host

    calls = set(session.new).union(session.dirty)
    for call in calls:
        if not isinstance(call, Call):
            continue
        if call not in session.new and not session.is_modified(
            call, include_collections=False
        ):
            continue

        related_host = call.__dict__.get("host")
        if related_host is not None and (
            call.host_id is None or related_host.id == call.host_id
        ):
            host = related_host
        elif call.host_id is not None:
            host = session.get(Host, call.host_id)
        else:
            host = None
        validate_caller_host_identity(
            call.caller_id,
            host.user_id if host is not None else None,
        )


@event.listens_for(Session, "after_flush_postexec")
def clear_call_status_origins(session: Session, _flush_context: object) -> None:
    """Reset transition tracking after the database has persisted a status."""
    for instance in session.identity_map.values():
        if isinstance(instance, Call):
            instance.__dict__.pop("_call_status_origin", None)
