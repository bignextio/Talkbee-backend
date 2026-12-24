"""Marketing referral campaigns with independent rewards and attribution.

Adds campaigns, their codes, batches, expenses and per-user attribution.
Campaign referrals share the referrals table: the referrer becomes optional
(friend-only campaigns) and each campaign referral stores the rules that
applied when it was accepted. Code-specific registration bonuses move into
marketing campaigns, keeping their code, so existing QR codes keep working.

Revision ID: 20261224_0001
Revises: 20261223_0002
Create Date: 2026-12-24
"""
import re
import uuid
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261224_0001"
down_revision: Union[str, Sequence[str], None] = "20261223_0002"
branch_labels = None
depends_on = None

CODE_PATTERN = "^[A-Z0-9][A-Z0-9_-]{2,39}$"
USER_CODE_PATTERN = "^[0-9A-F]{10}$"
SLUG_PATTERN = "^[a-z0-9][a-z0-9_-]{1,59}$"
UTM_PATTERN = "^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$"


def _in(column, values):
    return f"{column} IN (" + ",".join(f"'{v}'" for v in values) + ")"


EVENT_TYPES_OLD = (
    "link_created", "link_shared", "link_opened", "install_attributed",
    "registration_completed", "qualified", "reward_credited", "rejected", "expired",
)
EVENT_TYPES_NEW = (
    "link_created", "link_shared", "link_opened", "first_open", "install_attributed",
    "registration_completed", "qualified", "reward_credited", "rejected", "expired",
)
SOURCES_OLD = ("install_referrer", "link", "manual", "signup")
SOURCES_NEW = ("install_referrer", "link", "manual", "signup", "legacy_utm")

VALIDATE_REFERRAL_OLD = """
    CREATE OR REPLACE FUNCTION fn_validate_referral() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NOT EXISTS (SELECT 1 FROM referral_codes
            WHERE referral_code = NEW.referral_code AND user_id = NEW.referrer_user_id) THEN
            RAISE EXCEPTION 'referral code must belong to referrer' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END;
    $$;
"""
# Campaign referrals are checked by ck_referrals_kind and their foreign keys.
VALIDATE_REFERRAL_NEW = """
    CREATE OR REPLACE FUNCTION fn_validate_referral() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
        IF NEW.campaign_id IS NULL AND NOT EXISTS (SELECT 1 FROM referral_codes
            WHERE referral_code = NEW.referral_code AND user_id = NEW.referrer_user_id) THEN
            RAISE EXCEPTION 'referral code must belong to referrer' USING ERRCODE = '23514';
        END IF;
        RETURN NEW;
    END;
    $$;
"""


def upgrade() -> None:
    op.create_table(
        "marketing_campaigns",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("description", sa.String(500)),
        sa.Column("slug", sa.String(60), nullable=False),
        sa.Column("campaign_type", sa.String(30), nullable=False, server_default=sa.text("'other'")),
        sa.Column("status", sa.String(20), nullable=False, server_default=sa.text("'draft'")),
        sa.Column("starts_at", sa.DateTime(timezone=True)),
        sa.Column("ends_at", sa.DateTime(timezone=True)),
        sa.Column("timezone", sa.String(64), nullable=False, server_default=sa.text("'Asia/Kolkata'")),
        sa.Column("internal_notes", sa.Text()),
        sa.Column("utm_source", sa.String(100)),
        sa.Column("utm_medium", sa.String(100)),
        sa.Column("utm_campaign", sa.String(100)),
        sa.Column("reward_recipient_mode", sa.String(30), nullable=False, server_default=sa.text("'none'")),
        sa.Column("beneficiary_user_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", name="fk_marketing_campaigns_beneficiary")),
        sa.Column("reward_type", sa.String(20), nullable=False, server_default=sa.text("'fixed_coins'")),
        sa.Column("referrer_reward_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("referrer_reward_coins", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("friend_reward_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("friend_reward_coins", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("use_global_qualification", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("qualification_event", sa.String(40), nullable=False, server_default=sa.text("'paid_call_purchased_coins'")),
        sa.Column("min_call_seconds", sa.Integer(), nullable=False, server_default=sa.text("60")),
        sa.Column("qualification_window_days", sa.Integer(), nullable=False, server_default=sa.text("30")),
        sa.Column("claim_window_hours", sa.Integer(), nullable=False, server_default=sa.text("24")),
        sa.Column("minimum_beneficiary_account_age_days", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("min_purchase_coins", sa.Integer()),
        sa.Column("min_purchased_coins_spent", sa.Integer()),
        sa.Column("fraud_checks_enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("max_lifetime_referrals", sa.Integer()),
        sa.Column("max_daily_referrals", sa.Integer()),
        sa.Column("max_network_signups_per_day", sa.Integer()),
        sa.Column("manual_review_threshold_per_day", sa.Integer()),
        sa.Column("hold_all_for_review", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("signup_bonus_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("created_by_admin_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("admin_users.id", name="fk_marketing_campaigns_created_by")),
        sa.Column("activated_at", sa.DateTime(timezone=True)),
        sa.Column("archived_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("slug", name="uq_marketing_campaigns_slug"),
        sa.CheckConstraint(_in("campaign_type", ("qr_marketing", "influencer", "social_media", "college", "affiliate", "offline", "other")),
                           name="ck_marketing_campaigns_type"),
        sa.CheckConstraint(_in("status", ("draft", "active", "paused", "completed", "archived")), name="ck_marketing_campaigns_status"),
        sa.CheckConstraint(_in("reward_recipient_mode", ("designated_account", "beneficiary_account", "none")),
                           name="ck_marketing_campaigns_recipient_mode"),
        sa.CheckConstraint(_in("reward_type", ("fixed_coins",)), name="ck_marketing_campaigns_reward_type"),
        sa.CheckConstraint(_in("qualification_event", ("registration", "first_purchase", "paid_call", "paid_call_purchased_coins")),
                           name="ck_marketing_campaigns_qualification"),
        sa.CheckConstraint(f"slug ~ '{SLUG_PATTERN}'", name="ck_marketing_campaigns_slug_format"),
        sa.CheckConstraint("ends_at IS NULL OR starts_at IS NULL OR ends_at > starts_at", name="ck_marketing_campaigns_dates"),
        sa.CheckConstraint(
            "referrer_reward_coins >= 0 AND friend_reward_coins >= 0"
            " AND (NOT referrer_reward_enabled OR referrer_reward_coins > 0)"
            " AND (NOT friend_reward_enabled OR friend_reward_coins > 0)",
            name="ck_marketing_campaigns_rewards",
        ),
        sa.CheckConstraint("reward_recipient_mode <> 'none' OR NOT referrer_reward_enabled",
                           name="ck_marketing_campaigns_no_recipient_no_reward"),
        sa.CheckConstraint(
            "min_call_seconds >= 0 AND qualification_window_days > 0 AND claim_window_hours > 0"
            " AND minimum_beneficiary_account_age_days >= 0"
            " AND (min_purchase_coins IS NULL OR min_purchase_coins > 0)"
            " AND (min_purchased_coins_spent IS NULL OR min_purchased_coins_spent > 0)",
            name="ck_marketing_campaigns_qualification_values",
        ),
        sa.CheckConstraint(
            "(max_lifetime_referrals IS NULL OR max_lifetime_referrals > 0)"
            " AND (max_daily_referrals IS NULL OR max_daily_referrals > 0)"
            " AND (max_network_signups_per_day IS NULL OR max_network_signups_per_day > 0)"
            " AND (manual_review_threshold_per_day IS NULL OR manual_review_threshold_per_day > 0)",
            name="ck_marketing_campaigns_limits",
        ),
    )
    op.create_index("ix_marketing_campaigns_status_created", "marketing_campaigns", ["status", "created_at"])

    op.create_table(
        "marketing_campaign_codes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("campaign_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("marketing_campaigns.id", name="fk_marketing_campaign_codes_campaign"), nullable=False),
        sa.Column("code", sa.String(40), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_by_admin_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("admin_users.id", name="fk_marketing_campaign_codes_created_by")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("retired_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("code", name="uq_marketing_campaign_codes_code"),
        sa.CheckConstraint(f"code ~ '{CODE_PATTERN}'", name="ck_marketing_campaign_codes_format"),
        sa.CheckConstraint(f"code !~ '{USER_CODE_PATTERN}'", name="ck_marketing_campaign_codes_not_user_shape"),
        sa.CheckConstraint("is_active = (retired_at IS NULL)", name="ck_marketing_campaign_codes_retired"),
    )
    op.create_index("uq_marketing_campaign_codes_active", "marketing_campaign_codes", ["campaign_id"],
                    unique=True, postgresql_where=sa.text("is_active"))

    op.create_table(
        "marketing_campaign_batches",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("campaign_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("marketing_campaigns.id", name="fk_marketing_campaign_batches_campaign"), nullable=False),
        sa.Column("name", sa.String(120), nullable=False),
        sa.Column("utm_content", sa.String(100), nullable=False),
        sa.Column("distribution_location", sa.String(200)),
        sa.Column("quantity_distributed", sa.Integer()),
        sa.Column("notes", sa.String(500)),
        sa.Column("created_by_admin_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("admin_users.id", name="fk_marketing_campaign_batches_created_by")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("campaign_id", "utm_content", name="uq_marketing_campaign_batches_content"),
        sa.CheckConstraint(f"utm_content ~ '{UTM_PATTERN}'", name="ck_marketing_campaign_batches_content"),
        sa.CheckConstraint("quantity_distributed IS NULL OR quantity_distributed >= 0", name="ck_marketing_campaign_batches_quantity"),
    )

    op.create_table(
        "marketing_campaign_expenses",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("campaign_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("marketing_campaigns.id", name="fk_marketing_campaign_expenses_campaign"), nullable=False),
        sa.Column("amount", sa.Numeric(12, 2), nullable=False),
        sa.Column("incurred_on", sa.Date(), nullable=False),
        sa.Column("category", sa.String(40)),
        sa.Column("description", sa.String(255), nullable=False),
        sa.Column("created_by_admin_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("admin_users.id", name="fk_marketing_campaign_expenses_created_by")),
        sa.Column("voided_at", sa.DateTime(timezone=True)),
        sa.Column("voided_by_admin_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("admin_users.id", name="fk_marketing_campaign_expenses_voided_by")),
        sa.Column("void_reason", sa.String(255)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("amount > 0", name="ck_marketing_campaign_expenses_amount"),
        sa.CheckConstraint("(voided_at IS NULL) = (voided_by_admin_id IS NULL)", name="ck_marketing_campaign_expenses_void"),
    )
    op.create_index("ix_marketing_campaign_expenses_campaign_date", "marketing_campaign_expenses", ["campaign_id", "incurred_on"])

    # Campaign referrals share the referrals table.
    op.alter_column("referrals", "referrer_user_id", existing_type=postgresql.UUID(as_uuid=True), nullable=True)
    op.alter_column("referrals", "referral_code", existing_type=sa.String(10), nullable=True)
    op.add_column("referrals", sa.Column("campaign_id", postgresql.UUID(as_uuid=True),
                                         sa.ForeignKey("marketing_campaigns.id", name="fk_referrals_campaign")))
    op.add_column("referrals", sa.Column("campaign_code_id", postgresql.UUID(as_uuid=True),
                                         sa.ForeignKey("marketing_campaign_codes.id", name="fk_referrals_campaign_code")))
    op.add_column("referrals", sa.Column("campaign_batch_id", postgresql.UUID(as_uuid=True),
                                         sa.ForeignKey("marketing_campaign_batches.id", name="fk_referrals_campaign_batch")))
    op.add_column("referrals", sa.Column("rules_snapshot", postgresql.JSONB()))
    op.create_check_constraint(
        "ck_referrals_kind", "referrals",
        "(campaign_id IS NULL AND referral_code IS NOT NULL AND referrer_user_id IS NOT NULL"
        " AND campaign_code_id IS NULL AND rules_snapshot IS NULL)"
        " OR (campaign_id IS NOT NULL AND referral_code IS NULL AND campaign_code_id IS NOT NULL"
        " AND rules_snapshot IS NOT NULL)",
    )
    op.drop_constraint("ck_referrals_attribution_source", "referrals", type_="check")
    op.create_check_constraint("ck_referrals_attribution_source", "referrals",
                               f"attribution_source IS NULL OR {_in('attribution_source', SOURCES_NEW)}")
    op.create_index("ix_referrals_campaign_created", "referrals", ["campaign_id", "created_at"],
                    postgresql_where=sa.text("campaign_id IS NOT NULL"))
    op.execute(VALIDATE_REFERRAL_NEW)

    op.create_table(
        "marketing_attributions",
        sa.Column("user_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("users.id", name="fk_marketing_attributions_user"), primary_key=True),
        sa.Column("campaign_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("marketing_campaigns.id", name="fk_marketing_attributions_campaign"), nullable=False),
        sa.Column("campaign_code_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("marketing_campaign_codes.id", name="fk_marketing_attributions_code"), nullable=False),
        sa.Column("batch_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("marketing_campaign_batches.id", name="fk_marketing_attributions_batch")),
        sa.Column("referral_id", postgresql.UUID(as_uuid=True),
                  sa.ForeignKey("referrals.id", name="fk_marketing_attributions_referral")),
        sa.Column("source", sa.String(30), nullable=False),
        sa.Column("outcome", sa.String(30), nullable=False),
        sa.Column("utm_source", sa.String(100)),
        sa.Column("utm_medium", sa.String(100)),
        sa.Column("utm_campaign", sa.String(100)),
        sa.Column("utm_content", sa.String(100)),
        sa.Column("first_open_at", sa.DateTime(timezone=True)),
        sa.Column("registered_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(_in("source", ("install_referrer", "link", "manual", "signup", "legacy_utm")),
                           name="ck_marketing_attributions_source"),
        sa.CheckConstraint(_in("outcome", ("referred", "tracked", "not_eligible", "limit_reached", "campaign_inactive")),
                           name="ck_marketing_attributions_outcome"),
    )
    op.create_index("ix_marketing_attributions_campaign_registered", "marketing_attributions", ["campaign_id", "registered_at"])
    op.create_index("ix_marketing_attributions_batch", "marketing_attributions", ["batch_id"])

    # Funnel events carry the campaign, batch and reported UTM tags.
    op.alter_column("referral_events", "referral_code", existing_type=sa.String(10), type_=sa.String(40))
    op.add_column("referral_events", sa.Column("campaign_id", postgresql.UUID(as_uuid=True),
                                               sa.ForeignKey("marketing_campaigns.id", name="fk_referral_events_campaign")))
    op.add_column("referral_events", sa.Column("batch_id", postgresql.UUID(as_uuid=True),
                                               sa.ForeignKey("marketing_campaign_batches.id", name="fk_referral_events_batch")))
    for column in ("utm_source", "utm_medium", "utm_campaign", "utm_content"):
        op.add_column("referral_events", sa.Column(column, sa.String(100)))
    op.add_column("referral_events", sa.Column("visitor_hash", sa.String(64)))
    op.drop_constraint("ck_referral_events_type", "referral_events", type_="check")
    op.create_check_constraint("ck_referral_events_type", "referral_events", _in("event_type", EVENT_TYPES_NEW))
    op.create_index("uq_referral_events_first_open_visitor", "referral_events", ["visitor_hash"], unique=True,
                    postgresql_where=sa.text("event_type = 'first_open'"))
    op.create_index("ix_referral_events_campaign_type_created", "referral_events", ["campaign_id", "event_type", "created_at"],
                    postgresql_where=sa.text("campaign_id IS NOT NULL"))

    op.add_column("bonus_campaigns", sa.Column("marketing_campaign_id", postgresql.UUID(as_uuid=True),
                                               sa.ForeignKey("marketing_campaigns.id", name="fk_bonus_campaigns_marketing_campaign")))
    op.create_unique_constraint("uq_bonus_campaigns_marketing_campaign_id", "bonus_campaigns", ["marketing_campaign_id"])

    _move_bonus_campaigns()


def _slug(code: str, taken: set[str]) -> str:
    base = re.sub(r"[^a-z0-9_-]", "-", code.lower()).strip("-_") or "campaign"
    base = base[:50] if re.match(r"^[a-z0-9]", base) else f"c{base}"[:50]
    if len(base) < 2:
        base = f"{base}-campaign"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    taken.add(slug)
    return slug


def _move_bonus_campaigns() -> None:
    """Each code-specific registration bonus becomes a marketing campaign.

    The bonus row, its grants and its code stay as they are; the campaign
    links to it. Campaigns start without referral rewards, so nothing new is
    paid until an admin sets them up.
    """
    bind = op.get_bind()
    rows = bind.execute(sa.text(
        "SELECT id, campaign_code, name, description, enabled, starts_at, ends_at, created_at"
        " FROM bonus_campaigns WHERE campaign_code IS NOT NULL ORDER BY created_at"
    )).mappings().all()
    taken: set[str] = set()
    for row in rows:
        code = row["campaign_code"].strip().upper()
        usable = (re.fullmatch(CODE_PATTERN, code) is not None and re.fullmatch(USER_CODE_PATTERN, code) is None
                  and not bind.execute(sa.text("SELECT 1 FROM referral_codes WHERE referral_code = :c"), {"c": code}).first())
        if not usable:
            # Keeps the bonus working by its utm_campaign; the campaign gets a fresh code.
            code = f"MKT{uuid.uuid4().hex[:8].upper()}G"
        ended = row["ends_at"] is not None and bind.execute(sa.text("SELECT :e <= now()"), {"e": row["ends_at"]}).scalar()
        status = "completed" if row["enabled"] and ended else ("active" if row["enabled"] else "paused")
        campaign_id = uuid.uuid4()
        bind.execute(sa.text(
            "INSERT INTO marketing_campaigns (id, name, description, slug, campaign_type, status, starts_at, ends_at,"
            " utm_campaign, use_global_qualification, activated_at, created_at, internal_notes, signup_bonus_enabled)"
            " VALUES (:id, :name, :description, :slug, 'other', :status, :starts_at, :ends_at, :utm, true,"
            " :activated_at, :created_at, :notes, :bonus_enabled)"
        ), {
            "activated_at": None if status == "paused" else row["created_at"],
            "bonus_enabled": bool(row["enabled"]),
            "id": campaign_id, "name": row["name"][:120], "description": (row["description"] or "")[:500] or None,
            "slug": _slug(row["campaign_code"], taken), "status": status, "starts_at": row["starts_at"],
            "ends_at": row["ends_at"], "utm": row["campaign_code"][:100], "created_at": row["created_at"],
            "notes": "Moved from the registration bonus campaign with the same code.",
        })
        bind.execute(sa.text(
            "INSERT INTO marketing_campaign_codes (campaign_id, code, created_at) VALUES (:campaign_id, :code, :created_at)"
        ), {"campaign_id": campaign_id, "code": code, "created_at": row["created_at"]})
        bind.execute(sa.text("UPDATE bonus_campaigns SET marketing_campaign_id = :campaign_id WHERE id = :id"),
                     {"campaign_id": campaign_id, "id": row["id"]})


def downgrade() -> None:
    bind = op.get_bind()
    # Campaign referrals hold rewards and wallet links: never drop them silently.
    if bind.execute(sa.text("SELECT 1 FROM referrals WHERE campaign_id IS NOT NULL LIMIT 1")).first():
        raise RuntimeError("Campaign referrals exist; downgrading would lose reward history. Aborting.")

    op.drop_constraint("uq_bonus_campaigns_marketing_campaign_id", "bonus_campaigns", type_="unique")
    op.drop_constraint("fk_bonus_campaigns_marketing_campaign", "bonus_campaigns", type_="foreignkey")
    op.drop_column("bonus_campaigns", "marketing_campaign_id")

    op.drop_index("ix_referral_events_campaign_type_created", table_name="referral_events")
    op.drop_index("uq_referral_events_first_open_visitor", table_name="referral_events")
    # First opens are analytics only and have no place in the old schema.
    op.execute("DELETE FROM referral_events WHERE event_type = 'first_open'")
    op.drop_constraint("ck_referral_events_type", "referral_events", type_="check")
    op.create_check_constraint("ck_referral_events_type", "referral_events", _in("event_type", EVENT_TYPES_OLD))
    op.drop_constraint("fk_referral_events_batch", "referral_events", type_="foreignkey")
    op.drop_constraint("fk_referral_events_campaign", "referral_events", type_="foreignkey")
    for column in ("visitor_hash", "utm_content", "utm_campaign", "utm_medium", "utm_source", "batch_id", "campaign_id"):
        op.drop_column("referral_events", column)
    op.execute("UPDATE referral_events SET referral_code = NULL WHERE length(referral_code) > 10")
    op.alter_column("referral_events", "referral_code", existing_type=sa.String(40), type_=sa.String(10))

    op.drop_index("ix_marketing_attributions_batch", table_name="marketing_attributions")
    op.drop_index("ix_marketing_attributions_campaign_registered", table_name="marketing_attributions")
    op.drop_table("marketing_attributions")

    op.execute(VALIDATE_REFERRAL_OLD)
    op.drop_index("ix_referrals_campaign_created", table_name="referrals")
    op.drop_constraint("ck_referrals_attribution_source", "referrals", type_="check")
    op.create_check_constraint("ck_referrals_attribution_source", "referrals",
                               f"attribution_source IS NULL OR {_in('attribution_source', SOURCES_OLD)}")
    op.drop_constraint("ck_referrals_kind", "referrals", type_="check")
    op.drop_constraint("fk_referrals_campaign_batch", "referrals", type_="foreignkey")
    op.drop_constraint("fk_referrals_campaign_code", "referrals", type_="foreignkey")
    op.drop_constraint("fk_referrals_campaign", "referrals", type_="foreignkey")
    for column in ("rules_snapshot", "campaign_batch_id", "campaign_code_id", "campaign_id"):
        op.drop_column("referrals", column)
    op.alter_column("referrals", "referral_code", existing_type=sa.String(10), nullable=False)
    op.alter_column("referrals", "referrer_user_id", existing_type=postgresql.UUID(as_uuid=True), nullable=False)

    op.drop_index("ix_marketing_campaign_expenses_campaign_date", table_name="marketing_campaign_expenses")
    op.drop_table("marketing_campaign_expenses")
    op.drop_table("marketing_campaign_batches")
    op.drop_index("uq_marketing_campaign_codes_active", table_name="marketing_campaign_codes")
    op.drop_table("marketing_campaign_codes")
    op.drop_index("ix_marketing_campaigns_status_created", table_name="marketing_campaigns")
    op.drop_table("marketing_campaigns")
