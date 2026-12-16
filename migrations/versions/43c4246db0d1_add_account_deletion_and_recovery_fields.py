
"""add account deletion and recovery fields

Revision ID: 43c4246db0d1
Revises: 5f9dace3447a
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "43c4246db0d1"
down_revision: Union[str, Sequence[str], None] = "5f9dace3447a"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Add account deletion and recovery fields."""

    op.add_column(
        "users",
        sa.Column(
            "is_deletion_requested",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )

    op.add_column(
        "users",
        sa.Column(
            "deletion_requested_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    op.add_column(
        "users",
        sa.Column(
            "scheduled_deletion_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    op.add_column(
        "users",
        sa.Column(
            "deletion_reason",
            sa.String(length=50),
            nullable=True,
        ),
    )

    op.add_column(
        "users",
        sa.Column(
            "deletion_feedback",
            sa.Text(),
            nullable=True,
        ),
    )

    op.add_column(
        "users",
        sa.Column(
            "deleted_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    op.add_column(
        "users",
        sa.Column(
            "tokens_invalidated_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    # Ensure pending deletion requests have valid timestamps.
    op.create_check_constraint(
        "ck_users_deletion_request_valid",
        "users",
        """
        NOT is_deletion_requested
        OR (
            deletion_requested_at IS NOT NULL
            AND scheduled_deletion_at IS NOT NULL
            AND deletion_reason IS NOT NULL
            AND scheduled_deletion_at > deletion_requested_at
            AND deleted_at IS NULL
        )
        """,
    )

    # Prevent finalized accounts from remaining active.
    op.create_check_constraint(
        "ck_users_deleted_account_inactive",
        "users",
        """
        deleted_at IS NULL
        OR (
            NOT is_active
            AND NOT is_deletion_requested
        )
        """,
    )

    # Efficiently locate accounts due for deletion.
    op.create_index(
        "ix_users_pending_deletion_deadline",
        "users",
        ["scheduled_deletion_at"],
        unique=False,
        postgresql_where=sa.text(
            "is_deletion_requested = true"
        ),
    )


def downgrade() -> None:
    """Remove account deletion and recovery fields."""

    op.drop_index(
        "ix_users_pending_deletion_deadline",
        table_name="users",
    )

    op.drop_constraint(
        "ck_users_deleted_account_inactive",
        "users",
        type_="check",
    )

    op.drop_constraint(
        "ck_users_deletion_request_valid",
        "users",
        type_="check",
    )

    op.drop_column("users", "tokens_invalidated_at")
    op.drop_column("users", "deleted_at")
    op.drop_column("users", "deletion_feedback")
    op.drop_column("users", "deletion_reason")
    op.drop_column("users", "scheduled_deletion_at")
    op.drop_column("users", "deletion_requested_at")
    op.drop_column("users", "is_deletion_requested")
