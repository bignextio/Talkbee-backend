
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


def _users_state():
    inspector = sa.inspect(op.get_bind())
    columns = {column["name"] for column in inspector.get_columns("users")}
    checks = {
        constraint["name"]
        for constraint in inspector.get_check_constraints("users")
    }
    indexes = {index["name"] for index in inspector.get_indexes("users")}
    return columns, checks, indexes


def upgrade() -> None:
    """Add account deletion and recovery fields.

    Idempotent: a database that ran the superseded 20261216_0002 revision
    already has users.deleted_at, so every object is added only if missing.
    """

    columns, checks, indexes = _users_state()

    new_columns = [
        sa.Column(
            "is_deletion_requested",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("deletion_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("scheduled_deletion_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("deletion_reason", sa.String(length=50), nullable=True),
        sa.Column("deletion_feedback", sa.Text(), nullable=True),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("tokens_invalidated_at", sa.DateTime(timezone=True), nullable=True),
    ]
    for column in new_columns:
        if column.name not in columns:
            op.add_column("users", column)

    # Ensure pending deletion requests have valid timestamps.
    if "ck_users_deletion_request_valid" not in checks:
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

    # Prevent finalized accounts from remaining active. A database that ran
    # the superseded revision may hold rows that break this rule, so those
    # rows are made inactive first.
    if "ck_users_deleted_account_inactive" not in checks:
        op.execute(
            sa.text(
                "UPDATE users SET is_active = false "
                "WHERE deleted_at IS NOT NULL AND is_active"
            )
        )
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
    if "ix_users_pending_deletion_deadline" not in indexes:
        op.create_index(
            "ix_users_pending_deletion_deadline",
            "users",
            ["scheduled_deletion_at"],
            unique=False,
            postgresql_where=sa.text("is_deletion_requested = true"),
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
    # Shared with user management; retain this column and its historical data.
    op.drop_column("users", "deletion_feedback")
    op.drop_column("users", "deletion_reason")
    op.drop_column("users", "scheduled_deletion_at")
    op.drop_column("users", "deletion_requested_at")
    op.drop_column("users", "is_deletion_requested")
