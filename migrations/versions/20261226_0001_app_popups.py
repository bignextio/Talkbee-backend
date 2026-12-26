"""Popups shown in the app (offers and alerts from the admin panel).

Adds two new tables; no existing table or row changes.

Revision ID: 20261226_0001
Revises: 20261225_0002
Create Date: 2026-12-26
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261226_0001"
down_revision: Union[str, Sequence[str], None] = "20261225_0002"
branch_labels = None
depends_on = None


def _in(column, values):
    return f"{column} IN (" + ",".join(f"'{v}'" for v in values) + ")"


def upgrade() -> None:
    op.create_table(
        "app_popups",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("style", sa.String(10), nullable=False, server_default="alert"),
        sa.Column("kicker", sa.String(30)),
        sa.Column("title", sa.String(60), nullable=False),
        sa.Column("message", sa.String(240)),
        sa.Column("highlight", sa.String(40)),
        sa.Column("image_url", sa.String(500)),
        sa.Column("button_label", sa.String(24), nullable=False),
        sa.Column("link", sa.String(120), nullable=False),
        sa.Column("show_countdown", sa.Boolean, nullable=False, server_default=sa.text("false")),
        sa.Column("audience", sa.String(16), nullable=False),
        sa.Column("platform", sa.String(10), nullable=False, server_default="all"),
        sa.Column("target_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE")),
        sa.Column("frequency", sa.String(12), nullable=False, server_default="once"),
        sa.Column("priority", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("starts_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column(
            "created_by_admin_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("admin_users.id", ondelete="SET NULL")
        ),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(_in("audience", ("everyone", "hosts", "callers", "user")), name="ck_app_popups_audience"),
        sa.CheckConstraint(_in("platform", ("all", "android", "ios")), name="ck_app_popups_platform"),
        sa.CheckConstraint(_in("frequency", ("once", "daily", "every_open")), name="ck_app_popups_frequency"),
        sa.CheckConstraint(_in("style", ("offer", "alert")), name="ck_app_popups_style"),
        sa.CheckConstraint("audience <> 'user' OR target_user_id IS NOT NULL", name="ck_app_popups_user_target"),
        sa.CheckConstraint("ends_at IS NULL OR ends_at > starts_at", name="ck_app_popups_window"),
    )
    op.create_index("ix_app_popups_live", "app_popups", ["is_active", "starts_at"])
    op.create_table(
        "app_popup_views",
        sa.Column(
            "popup_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("app_popups.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column(
            "user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("view_count", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("tap_count", sa.Integer, nullable=False, server_default=sa.text("0")),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("last_tapped_at", sa.DateTime(timezone=True)),
    )


def downgrade() -> None:
    op.drop_table("app_popup_views")
    op.drop_index("ix_app_popups_live", table_name="app_popups")
    op.drop_table("app_popups")
