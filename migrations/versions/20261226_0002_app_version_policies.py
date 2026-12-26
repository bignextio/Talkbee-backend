"""App update policies: latest and minimum supported version per platform.

Adds one table with a row for android and one for ios. Both start with
updates turned off, so nothing changes for anyone until an admin sets them.

Revision ID: 20261226_0002
Revises: 20261226_0001
Create Date: 2026-12-26
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261226_0002"
down_revision: Union[str, Sequence[str], None] = "20261226_0001"
branch_labels = None
depends_on = None

PLAY_URL = "https://play.google.com/store/apps/details?id=io.bignext.emotalker"


def upgrade() -> None:
    table = op.create_table(
        "app_version_policies",
        sa.Column("platform", sa.String(10), primary_key=True),
        sa.Column("latest_version", sa.String(20), nullable=False, server_default="1.0.0"),
        sa.Column("latest_build", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("min_supported_version", sa.String(20), nullable=False, server_default="1.0.0"),
        sa.Column("min_supported_build", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("force_update", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("update_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("store_url", sa.String(300)),
        sa.Column("release_title", sa.String(80)),
        sa.Column("release_notes", sa.String(1000)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column(
            "updated_by_admin_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("admin_users.id", ondelete="SET NULL"),
        ),
        sa.CheckConstraint("platform IN ('android','ios')", name="ck_app_version_policies_platform"),
        sa.CheckConstraint(
            "latest_build >= 0 AND min_supported_build >= 0", name="ck_app_version_policies_builds"
        ),
    )
    # The App Store link is left empty: the app's App Store ID is not in the
    # code. An admin enters it before turning iOS updates on.
    op.bulk_insert(table, [{"platform": "android", "store_url": PLAY_URL}, {"platform": "ios", "store_url": None}])


def downgrade() -> None:
    op.drop_table("app_version_policies")
