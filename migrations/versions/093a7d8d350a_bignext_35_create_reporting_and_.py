
"""BIGNEXT-35 create reporting and moderation tables

Revision ID: 093a7d8d350a
Revises: 737d233ea721
Create Date: 2026-12-08 16:16:22.419179
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "093a7d8d350a"
down_revision: Union[str, Sequence[str], None] = "737d233ea721"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # --------------------------------------------------
    # 1. Administrator roles and account suspension
    # --------------------------------------------------

    op.add_column(
        "users",
        sa.Column(
            "role",
            sa.String(30),
            nullable=False,
            server_default=sa.text("'user'"),
        ),
    )

    op.add_column(
        "users",
        sa.Column(
            "suspended_until",
            sa.DateTime(timezone=True),
            nullable=True,
        ),
    )

    op.create_check_constraint(
        "ck_users_valid_role",
        "users",
        "role IN ('user', 'admin')",
    )

    # --------------------------------------------------
    # 2. User and host reports
    # --------------------------------------------------

    op.create_table(
        "user_reports",

        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),

        sa.Column(
            "reporter_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),

        sa.Column(
            "reported_user_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),

        sa.Column(
            "call_id",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),

        sa.Column(
            "reason",
            sa.String(50),
            nullable=False,
        ),

        sa.Column(
            "description",
            sa.Text(),
            nullable=True,
        ),

        sa.Column(
            "status",
            sa.String(30),
            nullable=False,
            server_default=sa.text("'pending'"),
        ),

        sa.Column(
            "admin_notes",
            sa.Text(),
            nullable=True,
        ),

        sa.Column(
            "reviewed_by",
            postgresql.UUID(as_uuid=True),
            nullable=True,
        ),

        sa.Column(
            "reviewed_at",
            sa.DateTime(timezone=True),
            nullable=True,
        ),

        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),

        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),

        # Foreign keys

        sa.ForeignKeyConstraint(
            ["reporter_id"],
            ["users.id"],
            name="fk_user_reports_reporter_id_users",
            ondelete="RESTRICT",
        ),

        sa.ForeignKeyConstraint(
            ["reported_user_id"],
            ["users.id"],
            name="fk_user_reports_reported_user_id_users",
            ondelete="RESTRICT",
        ),

        sa.ForeignKeyConstraint(
            ["call_id"],
            ["calls.id"],
            name="fk_user_reports_call_id_calls",
            ondelete="RESTRICT",
        ),

        # Validation constraints

        sa.CheckConstraint(
            "reporter_id <> reported_user_id",
            name="ck_user_reports_no_self_report",
        ),

        sa.CheckConstraint(
            "reason IN ("
            "'harassment', "
            "'abusive_language', "
            "'inappropriate_behavior', "
            "'spam', "
            "'fraud', "
            "'fake_profile', "
            "'underage_user', "
            "'other'"
            ")",
            name="ck_user_reports_valid_reason",
        ),

        sa.CheckConstraint(
            "status IN ("
            "'pending', "
            "'under_review', "
            "'resolved', "
            "'dismissed'"
            ")",
            name="ck_user_reports_valid_status",
        ),
    )

    # Report indexes

    op.create_index(
        "ix_user_reports_reporter_created",
        "user_reports",
        ["reporter_id", "created_at"],
    )

    op.create_index(
        "ix_user_reports_reported_created",
        "user_reports",
        ["reported_user_id", "created_at"],
    )

    op.create_index(
        "ix_user_reports_status_created",
        "user_reports",
        ["status", "created_at"],
    )

    op.create_index(
        "ix_user_reports_reason_created",
        "user_reports",
        ["reason", "created_at"],
    )

    op.create_index(
        "ix_user_reports_call_id",
        "user_reports",
        ["call_id"],
    )

    op.create_index(
        "ix_user_reports_created_at",
        "user_reports",
        ["created_at"],
    )

    # --------------------------------------------------
    # 3. Administrator moderation audit history
    # --------------------------------------------------

    op.create_table(
        "report_moderation_actions",

        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            primary_key=True,
            nullable=False,
            server_default=sa.text("gen_random_uuid()"),
        ),

        sa.Column(
            "report_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),

        sa.Column(
            "admin_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),

        sa.Column(
            "reported_user_id",
            postgresql.UUID(as_uuid=True),
            nullable=False,
        ),

        sa.Column(
            "action",
            sa.String(30),
            nullable=False,
        ),

        sa.Column(
            "reason",
            sa.Text(),
            nullable=False,
        ),

        sa.Column(
            "previous_status",
            sa.String(30),
            nullable=False,
        ),

        sa.Column(
            "new_status",
            sa.String(30),
            nullable=False,
        ),

        sa.Column(
            "previous_admin_notes",
            sa.Text(),
            nullable=True,
        ),

        sa.Column(
            "new_admin_notes",
            sa.Text(),
            nullable=True,
        ),

        sa.Column(
            "previous_is_active",
            sa.Boolean(),
            nullable=True,
        ),

        sa.Column(
            "new_is_active",
            sa.Boolean(),
            nullable=True,
        ),

        sa.Column(
            "previous_suspended_until",
            sa.DateTime(timezone=True),
            nullable=True,
        ),

        sa.Column(
            "new_suspended_until",
            sa.DateTime(timezone=True),
            nullable=True,
        ),

        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),

        # Foreign keys

        sa.ForeignKeyConstraint(
            ["report_id"],
            ["user_reports.id"],
            name="fk_report_moderation_report",
            ondelete="RESTRICT",
        ),

        sa.ForeignKeyConstraint(
            ["admin_id"],
            ["users.id"],
            name="fk_report_moderation_admin",
            ondelete="RESTRICT",
        ),

        sa.ForeignKeyConstraint(
            ["reported_user_id"],
            ["users.id"],
            name="fk_report_moderation_reported_user",
            ondelete="RESTRICT",
        ),

        # Validation constraints

        sa.CheckConstraint(
            "action IN ("
            "'review_update', "
            "'dismiss', "
            "'warning', "
            "'temporary_suspension', "
            "'permanent_deactivation', "
            "'close'"
            ")",
            name="ck_report_moderation_valid_action",
        ),

        sa.CheckConstraint(
            "previous_status IN ("
            "'pending', "
            "'under_review', "
            "'resolved', "
            "'dismissed'"
            ")",
            name="ck_report_moderation_previous_status",
        ),

        sa.CheckConstraint(
            "("
            "action = 'review_update' AND "
            "new_status IN ("
            "'pending', 'under_review', "
            "'resolved', 'dismissed'"
            ")"
            ") OR ("
            "action <> 'review_update' AND "
            "new_status IN ('resolved', 'dismissed')"
            ")",
            name="ck_report_moderation_new_status",
        ),

        sa.CheckConstraint(
            "length(trim(reason)) > 0",
            name="ck_report_moderation_reason_required",
        ),

        sa.CheckConstraint(
            "("
            "action = 'review_update' AND "
            "previous_is_active IS NULL AND "
            "new_is_active IS NULL AND "
            "previous_suspended_until IS NULL AND "
            "new_suspended_until IS NULL"
            ") OR ("
            "action <> 'review_update' AND "
            "previous_is_active IS NOT NULL AND "
            "new_is_active IS NOT NULL"
            ")",
            name="ck_report_moderation_account_state",
        ),
    )

    # Audit history indexes

    op.create_index(
        "ix_report_moderation_report_created",
        "report_moderation_actions",
        ["report_id", "created_at"],
    )

    op.create_index(
        "ix_report_moderation_user_created",
        "report_moderation_actions",
        ["reported_user_id", "created_at"],
    )

    op.create_index(
        "ix_report_moderation_admin_created",
        "report_moderation_actions",
        ["admin_id", "created_at"],
    )

    op.create_index(
        "ix_report_moderation_action_created",
        "report_moderation_actions",
        ["action", "created_at"],
    )


def downgrade() -> None:
    # Drop dependent audit table first.

    op.drop_table("report_moderation_actions")

    # Drop reports after removing audit dependencies.

    op.drop_table("user_reports")

    # Remove administrator role constraint.

    op.drop_constraint(
        "ck_users_valid_role",
        "users",
        type_="check",
    )

    # Remove account moderation columns.

    op.drop_column("users", "suspended_until")
    op.drop_column("users", "role")
