"""Referral program settings, lifecycle, fraud flags and funnel events.

Revision ID: 20261221_0004
Revises: 20261221_0003
Create Date: 2026-12-21
"""
import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261221_0004"
down_revision: Union[str, Sequence[str], None] = "20261221_0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

EVENT_TYPES = (
    "link_created", "link_shared", "link_opened", "install_attributed",
    "registration_completed", "qualified", "reward_credited", "rejected", "expired",
)


def _env_int(name: str, default: int) -> int:
    # Existing deployments keep the amounts they configured in .env.
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def upgrade() -> None:
    op.create_table(
        "referral_settings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("referrer_reward_coins", sa.Integer(), nullable=False),
        sa.Column("referred_user_reward_coins", sa.Integer(), nullable=False),
        sa.Column("max_referrals_per_user", sa.Integer(), nullable=True),
        sa.Column("minimum_account_age_days", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("qualification_event", sa.String(40), nullable=False),
        sa.Column("min_call_seconds", sa.Integer(), nullable=False),
        sa.Column("claim_window_hours", sa.Integer(), nullable=False),
        sa.Column("qualification_window_days", sa.Integer(), nullable=False, server_default=sa.text("30")),
        sa.Column("campaign_start_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("campaign_end_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("max_attributions_per_ip_per_day", sa.Integer(), nullable=False, server_default=sa.text("5")),
        sa.Column("max_referrals_per_referrer_per_day", sa.Integer(), nullable=False, server_default=sa.text("10")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("id = 1", name="ck_referral_settings_singleton"),
        sa.CheckConstraint("referrer_reward_coins > 0 AND referred_user_reward_coins > 0", name="ck_referral_settings_rewards"),
        sa.CheckConstraint("max_referrals_per_user IS NULL OR max_referrals_per_user > 0", name="ck_referral_settings_max_referrals"),
        sa.CheckConstraint("minimum_account_age_days >= 0", name="ck_referral_settings_account_age"),
        sa.CheckConstraint(
            "qualification_event IN ('paid_call_purchased_coins','paid_call','first_purchase')",
            name="ck_referral_settings_qualification_event",
        ),
        sa.CheckConstraint("min_call_seconds >= 0", name="ck_referral_settings_min_call"),
        sa.CheckConstraint("claim_window_hours > 0 AND qualification_window_days > 0", name="ck_referral_settings_windows"),
        sa.CheckConstraint(
            "max_attributions_per_ip_per_day > 0 AND max_referrals_per_referrer_per_day > 0",
            name="ck_referral_settings_velocity",
        ),
        sa.CheckConstraint(
            "campaign_end_at IS NULL OR campaign_start_at IS NULL OR campaign_end_at > campaign_start_at",
            name="ck_referral_settings_campaign_dates",
        ),
    )
    settings_table = sa.table(
        "referral_settings",
        sa.column("id", sa.Integer), sa.column("referrer_reward_coins", sa.Integer),
        sa.column("referred_user_reward_coins", sa.Integer), sa.column("max_referrals_per_user", sa.Integer),
        sa.column("qualification_event", sa.String), sa.column("min_call_seconds", sa.Integer),
        sa.column("claim_window_hours", sa.Integer),
    )
    op.bulk_insert(settings_table, [{
        "id": 1,
        "referrer_reward_coins": _env_int("REFERRAL_REFERRER_COINS", 100),
        "referred_user_reward_coins": _env_int("REFERRAL_REFERRED_COINS", 50),
        "max_referrals_per_user": 50,
        "qualification_event": "paid_call_purchased_coins",
        "min_call_seconds": _env_int("REFERRAL_MIN_CALL_SECONDS", 60),
        "claim_window_hours": _env_int("REFERRAL_CLAIM_WINDOW_HOURS", 24),
    }])

    op.drop_constraint("ck_referrals_status", "referrals", type_="check")
    op.create_check_constraint(
        "ck_referrals_status", "referrals",
        "status IN ('pending','registered','qualified','rewarded','rejected','expired')",
    )
    for column in (
        sa.Column("attribution_source", sa.String(30), nullable=True),
        sa.Column("attribution_campaign", sa.String(100), nullable=True),
        sa.Column("rewarded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejected_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("rejection_reason", sa.String(60), nullable=True),
        sa.Column("expired_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("flagged", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("flag_reasons", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
        sa.Column("ip_hash", sa.String(64), nullable=True),
        sa.Column("referred_identity_hash", sa.String(64), nullable=True),
        sa.Column("reviewed_by_admin_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("admin_users.id", name="fk_referrals_reviewed_by_admin_id"), nullable=True),
        sa.Column("reviewed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    ):
        op.add_column("referrals", column)
    op.create_check_constraint(
        "ck_referrals_attribution_source", "referrals",
        "attribution_source IS NULL OR attribution_source IN ('install_referrer','link','manual','signup')",
    )
    op.create_index("ix_referrals_status_created", "referrals", ["status", "created_at"])
    op.create_index("ix_referrals_ip_created", "referrals", ["ip_hash", "created_at"], postgresql_where=sa.text("ip_hash IS NOT NULL"))
    # A Google account is referred at most once, even after admin anonymisation.
    op.create_index(
        "uq_referrals_referred_identity", "referrals", ["referred_identity_hash"], unique=True,
        postgresql_where=sa.text("referred_identity_hash IS NOT NULL"),
    )
    op.execute(
        "UPDATE referrals r SET rewarded_at = sub.at FROM ("
        " SELECT referral_id, max(created_at) AS at FROM referral_rewards"
        " WHERE status = 'credited' GROUP BY referral_id) sub"
        " WHERE r.id = sub.referral_id AND r.status = 'rewarded'"
    )

    op.create_table(
        "referral_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("event_type", sa.String(30), nullable=False),
        sa.Column("referral_code", sa.String(10), nullable=True),
        sa.Column("referral_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("referrals.id", name="fk_referral_events_referral_id"), nullable=True),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("users.id", name="fk_referral_events_user_id"), nullable=True),
        sa.Column("channel", sa.String(30), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "event_type IN (" + ",".join(f"'{e}'" for e in EVENT_TYPES) + ")",
            name="ck_referral_events_type",
        ),
    )
    op.create_index("ix_referral_events_type_created", "referral_events", ["event_type", "created_at"])
    op.create_index("ix_referral_events_code_created", "referral_events", ["referral_code", "created_at"])
    op.create_index("ix_referral_events_referral", "referral_events", ["referral_id"])
    op.create_index(
        "uq_referral_events_link_created_user", "referral_events", ["user_id"], unique=True,
        postgresql_where=sa.text("event_type = 'link_created'"),
    )


def downgrade() -> None:
    op.drop_index("uq_referral_events_link_created_user", table_name="referral_events")
    op.drop_index("ix_referral_events_referral", table_name="referral_events")
    op.drop_index("ix_referral_events_code_created", table_name="referral_events")
    op.drop_index("ix_referral_events_type_created", table_name="referral_events")
    op.drop_table("referral_events")
    op.drop_index("uq_referrals_referred_identity", table_name="referrals")
    op.drop_index("ix_referrals_ip_created", table_name="referrals")
    op.drop_index("ix_referrals_status_created", table_name="referrals")
    op.drop_constraint("ck_referrals_attribution_source", "referrals", type_="check")
    for name in (
        "updated_at", "reviewed_at", "reviewed_by_admin_id", "referred_identity_hash", "ip_hash",
        "flag_reasons", "flagged", "expired_at", "rejection_reason", "rejected_at", "rewarded_at",
        "attribution_campaign", "attribution_source",
    ):
        op.drop_column("referrals", name)
    # Expired referrals did not exist before; they become rejected.
    op.execute("UPDATE referrals SET status = 'rejected' WHERE status = 'expired'")
    op.drop_constraint("ck_referrals_status", "referrals", type_="check")
    op.create_check_constraint(
        "ck_referrals_status", "referrals",
        "status IN ('pending','registered','qualified','rewarded','rejected')",
    )
    op.drop_table("referral_settings")
