from datetime import datetime
from uuid import UUID

from sqlalchemy import (
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    SmallInteger,
    Text,
    UniqueConstraint,
    Uuid,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base


class HostRating(Base):
    __tablename__ = "host_ratings"
    __table_args__ = (
        UniqueConstraint("call_id", name="uq_host_ratings_call_id"),
        CheckConstraint("rating BETWEEN 1 AND 5", name="ck_host_ratings_rating_range"),
        Index("ix_host_ratings_host_id", "host_id"),
        Index("ix_host_ratings_user_id", "user_id"),
    )

    id: Mapped[UUID] = mapped_column(
        Uuid(), primary_key=True, server_default=text("gen_random_uuid()")
    )
    call_id: Mapped[UUID] = mapped_column(
        Uuid(), ForeignKey("calls.id", name="fk_host_ratings_call_id_calls")
    )
    user_id: Mapped[UUID] = mapped_column(
        Uuid(), ForeignKey("users.id", name="fk_host_ratings_user_id_users")
    )
    host_id: Mapped[UUID] = mapped_column(
        Uuid(), ForeignKey("hosts.id", name="fk_host_ratings_host_id_hosts")
    )
    rating: Mapped[int] = mapped_column(SmallInteger)
    review: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )