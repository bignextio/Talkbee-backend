"""User model for Google-authenticated TalkBee users."""

import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, String, func, text
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates


from app.core.database import Base


class User(Base):
    """A TalkBee user linked to a Google account via Google's ``sub`` claim."""

    __tablename__ = "users"

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        primary_key=True,
        default=uuid.uuid4,
        server_default=text("gen_random_uuid()"),
    )
    google_id: Mapped[str | None] = mapped_column(
    String(255),
    unique=True,
    nullable=True,
)
    password_hash: Mapped[str | None] = mapped_column(
    String(255),
    nullable=True,
)
    email: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    profile_picture: Mapped[str | None] = mapped_column(String(1000), nullable=True)
    is_active: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default="true"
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

    host: Mapped["Host | None"] = relationship(
    "Host",
    back_populates="user",
    uselist=False,
    )

    @validates("email")
    def normalize_email(self, _key: str, value: str) -> str:
        """Store emails in a consistent, case-insensitive representation."""

        return value.strip().casefold()
