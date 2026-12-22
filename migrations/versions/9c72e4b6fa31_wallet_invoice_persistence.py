"""Wallet invoice persistence and optional outbox deduplication.

Downgrade destroys invoice history. Never downgrade in production without
a separately approved financial retention and recovery plan.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB, UUID

revision = "9c72e4b6fa31"
down_revision = "61606e2aa79a"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_unique_constraint("uq_coin_purchases_id_user", "coin_purchases", ["id", "user_id"])
    op.add_column("outbox_events", sa.Column("deduplication_key", sa.String(255), nullable=True))
    op.create_unique_constraint(
        "uq_outbox_events_deduplication_key", "outbox_events", ["deduplication_key"]
    )
    op.create_table(
        "wallet_invoice_sequences",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("issuer_scope", sa.String(128), nullable=False),
        sa.Column("series", sa.String(128), nullable=False),
        sa.Column("period", sa.String(128), nullable=False),
        sa.Column("last_value", sa.BigInteger(), server_default="0", nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("issuer_scope", "series", "period", name="uq_wallet_invoice_sequences_issuer_scope_series_period"),
        sa.CheckConstraint(
            "btrim(issuer_scope) <> '' AND btrim(series) <> '' AND btrim(period) <> ''",
            name="ck_wallet_invoice_sequences_scope",
        ),
        sa.CheckConstraint(
            "last_value >= 0",
            name="ck_wallet_invoice_sequences_value",
        ),
    )

    op.create_table(
        "wallet_invoices",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("purchase_id", UUID(as_uuid=True), nullable=False),
        sa.Column("user_id", UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(24), server_default="pending", nullable=False),
        sa.Column("sequence_id", UUID(as_uuid=True), nullable=True),
        sa.Column("invoice_number", sa.String(255), nullable=True),
        sa.Column("issued_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("payment_provider", sa.String(64), nullable=True),
        sa.Column("payment_reference", sa.String(128), nullable=True),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("purchased_coins", sa.BigInteger(), nullable=True),
        sa.Column("package_bonus_coins", sa.BigInteger(), nullable=True),
        sa.Column("offer_bonus_coins", sa.BigInteger(), nullable=True),
        sa.Column("total_credited_coins", sa.BigInteger(), nullable=True),
        sa.Column("original_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("paid_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("taxable_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("total_tax", sa.Numeric(18, 2), nullable=True),
        sa.Column("total_amount", sa.Numeric(18, 2), nullable=True),
        sa.Column("seller_snapshot", JSONB(none_as_null=True), nullable=True),
        sa.Column("buyer_snapshot", JSONB(none_as_null=True), nullable=True),
        sa.Column("place_of_supply_snapshot", JSONB(none_as_null=True), nullable=True),
        sa.Column("tax_snapshot", JSONB(none_as_null=True), nullable=True),
        sa.Column("line_items", JSONB(none_as_null=True), nullable=True),
        sa.Column("tax_components", JSONB(none_as_null=True), nullable=True),
        sa.Column("template_version", sa.String(64), nullable=True),
        sa.Column("financial_policy_version", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["purchase_id", "user_id"], ["coin_purchases.id", "coin_purchases.user_id"],
            name="fk_wallet_invoices_purchase_id_user_id",
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"],
            name="fk_wallet_invoices_user_id",
        ),
        sa.ForeignKeyConstraint(
            ["sequence_id"], ["wallet_invoice_sequences.id"],
            name="fk_wallet_invoices_sequence_id",
        ),
        sa.UniqueConstraint("purchase_id", name="uq_wallet_invoices_purchase_id"),
        sa.UniqueConstraint("sequence_id", "invoice_number", name="uq_wallet_invoices_sequence_id_invoice_number"),
        sa.CheckConstraint(
            "status IN ('pending', 'review_required', 'issued', 'failed')",
            name="ck_wallet_invoices_status",
        ),
        sa.CheckConstraint(
            "status = 'issued' OR (invoice_number IS NULL AND issued_at IS NULL)",
            name="ck_wallet_invoices_number",
        ),
        sa.CheckConstraint(
            "status <> 'issued' OR (sequence_id IS NOT NULL AND invoice_number IS NOT NULL "
            "AND issued_at IS NOT NULL AND payment_provider IS NOT NULL AND payment_reference "
            "IS NOT NULL AND paid_at IS NOT NULL AND currency IS NOT NULL AND purchased_coins "
            "IS NOT NULL AND package_bonus_coins IS NOT NULL AND offer_bonus_coins IS NOT "
            "NULL AND total_credited_coins IS NOT NULL AND paid_amount IS NOT NULL AND taxable_amount "
            "IS NOT NULL AND total_tax IS NOT NULL AND total_amount IS NOT NULL AND seller_snapshot "
            "IS NOT NULL AND buyer_snapshot IS NOT NULL AND place_of_supply_snapshot IS NOT "
            "NULL AND tax_snapshot IS NOT NULL AND line_items IS NOT NULL AND tax_components "
            "IS NOT NULL AND template_version IS NOT NULL AND financial_policy_version IS "
            "NOT NULL)",
            name="ck_wallet_invoices_issued",
        ),
        sa.CheckConstraint(
            "btrim(invoice_number) <> '' AND btrim(payment_provider) <> '' AND btrim(payment_reference) "
            "<> '' AND btrim(template_version) <> '' AND btrim(financial_policy_version) <> "
            "'' AND currency ~ '^[A-Z]{3}$'",
            name="ck_wallet_invoices_text",
        ),
        sa.CheckConstraint(
            "purchased_coins > 0 AND package_bonus_coins >= 0 AND offer_bonus_coins >= 0 AND "
            "total_credited_coins > 0 AND total_credited_coins = purchased_coins + package_bonus_coins "
            "+ offer_bonus_coins",
            name="ck_wallet_invoices_coins",
        ),
        sa.CheckConstraint(
            "original_amount >= 0 AND original_amount <> 'NaN' AND paid_amount >= 0 AND paid_amount "
            "<> 'NaN' AND taxable_amount >= 0 AND taxable_amount <> 'NaN' AND total_tax >= "
            "0 AND total_tax <> 'NaN' AND total_amount >= 0 AND total_amount <> 'NaN'",
            name="ck_wallet_invoices_money",
        ),
        sa.CheckConstraint(
            "original_amount >= paid_amount AND total_amount = paid_amount AND taxable_amount "
            "+ total_tax = total_amount AND (status <> 'issued' OR paid_amount > 0)",
            name="ck_wallet_invoices_balance",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(seller_snapshot) = 'object' AND seller_snapshot <> '{}'::jsonb",
            name="ck_wallet_invoices_seller",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(buyer_snapshot) = 'object' AND buyer_snapshot <> '{}'::jsonb",
            name="ck_wallet_invoices_buyer",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(place_of_supply_snapshot) = 'object' AND place_of_supply_snapshot "
            "<> '{}'::jsonb",
            name="ck_wallet_invoices_place_of_supply",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(tax_snapshot) = 'object' AND tax_snapshot <> '{}'::jsonb",
            name="ck_wallet_invoices_tax",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(line_items) = 'array' AND jsonb_array_length(line_items) > 0 AND "
            "NOT jsonb_path_exists(line_items, '$[*] ? (@.type() != \"object\" || @ == null)')",
            name="ck_wallet_invoices_items",
        ),
        sa.CheckConstraint(
            "jsonb_typeof(tax_components) = 'array' AND jsonb_array_length(tax_components) "
            "<= 16",
            name="ck_wallet_invoices_components",
        ),
    )
    op.create_index("ix_wallet_invoices_user_id_created_at", "wallet_invoices", ["user_id", "created_at"])
    op.create_index("ix_wallet_invoices_status_created_at", "wallet_invoices", ["status", "created_at"])

    op.create_table(
        "wallet_invoice_documents",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("invoice_id", UUID(as_uuid=True), nullable=False),
        sa.Column("status", sa.String(16), server_default="pending", nullable=False),
        sa.Column("object_key", sa.String(512), nullable=True),
        sa.Column("sha256", sa.String(64), nullable=True),
        sa.Column("size_bytes", sa.BigInteger(), nullable=True),
        sa.Column("mime_type", sa.String(64), nullable=True),
        sa.Column("template_version", sa.String(64), nullable=True),
        sa.Column("renderer_version", sa.String(64), nullable=True),
        sa.Column("generated_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_token", UUID(as_uuid=True), nullable=True),
        sa.Column("failure_code", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["invoice_id"], ["wallet_invoices.id"],
            name="fk_wallet_invoice_documents_invoice_id",
        ),
        sa.UniqueConstraint("invoice_id", name="uq_wallet_invoice_documents_invoice_id"),
        sa.UniqueConstraint("id", "invoice_id", name="uq_wallet_invoice_documents_id_invoice_id"),
        sa.UniqueConstraint("object_key", name="uq_wallet_invoice_documents_object_key"),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_wallet_invoice_documents_attempts",
        ),
        sa.CheckConstraint(
            "(status = 'processing' AND lease_expires_at IS NOT NULL AND lease_token IS NOT "
            "NULL) OR (status <> 'processing' AND lease_expires_at IS NULL AND lease_token "
            "IS NULL)",
            name="ck_wallet_invoice_documents_lease",
        ),
        sa.CheckConstraint(
            "failure_code ~ '^[a-zA-Z0-9_-]+$'",
            name="ck_wallet_invoice_documents_failure",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'ready', 'failed')",
            name="ck_wallet_invoice_documents_status",
        ),
        sa.CheckConstraint(
            "object_key ~ '^[A-Za-z0-9_-][A-Za-z0-9._/-]*$' AND object_key !~ '(^|/)[.]{1,2}(/|$)|//|/$'",
            name="ck_wallet_invoice_documents_key",
        ),
        sa.CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_wallet_invoice_documents_checksum",
        ),
        sa.CheckConstraint(
            "size_bytes BETWEEN 1 AND 5242880",
            name="ck_wallet_invoice_documents_size",
        ),
        sa.CheckConstraint(
            "status <> 'ready' OR (object_key IS NOT NULL AND sha256 IS NOT NULL AND size_bytes "
            "IS NOT NULL AND mime_type IS NOT NULL AND mime_type = 'application/pdf' AND template_version "
            "IS NOT NULL AND btrim(template_version) <> '' AND renderer_version IS NOT NULL "
            "AND btrim(renderer_version) <> '' AND generated_at IS NOT NULL AND next_retry_at "
            "IS NULL)",
            name="ck_wallet_invoice_documents_ready",
        ),
        sa.CheckConstraint(
            "next_retry_at IS NULL OR status = 'failed'",
            name="ck_wallet_invoice_documents_retry",
        ),
    )
    op.create_index("ix_wallet_invoice_documents_status_next_retry_at", "wallet_invoice_documents", ["status", "next_retry_at"])
    op.create_index("ix_wallet_invoice_documents_status_lease_expires_at", "wallet_invoice_documents", ["status", "lease_expires_at"])

    op.create_table(
        "wallet_invoice_email_deliveries",
        sa.Column("id", UUID(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("invoice_id", UUID(as_uuid=True), nullable=False),
        sa.Column("document_id", UUID(as_uuid=True), nullable=False),
        sa.Column("recipient_email", sa.String(320), nullable=False),
        sa.Column("idempotency_key", sa.String(255), nullable=False),
        sa.Column("status", sa.String(24), server_default="pending", nullable=False),
        sa.Column("provider_message_id", sa.String(255), nullable=True),
        sa.Column("attempt_count", sa.Integer(), server_default="0", nullable=False),
        sa.Column("next_retry_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("lease_token", UUID(as_uuid=True), nullable=True),
        sa.Column("failure_code", sa.String(64), nullable=True),
        sa.Column("accepted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("delivered_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(
            ["invoice_id"], ["wallet_invoices.id"],
            name="fk_wallet_invoice_email_deliveries_invoice_id",
        ),
        sa.ForeignKeyConstraint(
            ["document_id", "invoice_id"], ["wallet_invoice_documents.id", "wallet_invoice_documents.invoice_id"],
            name="fk_wallet_invoice_email_deliveries_document_id_invoice_id",
        ),
        sa.UniqueConstraint("idempotency_key", name="uq_wallet_invoice_email_deliveries_idempotency_key"),
        sa.CheckConstraint(
            "attempt_count >= 0",
            name="ck_wallet_invoice_email_deliveries_attempts",
        ),
        sa.CheckConstraint(
            "(status = 'processing' AND lease_expires_at IS NOT NULL AND lease_token IS NOT "
            "NULL) OR (status <> 'processing' AND lease_expires_at IS NULL AND lease_token "
            "IS NULL)",
            name="ck_wallet_invoice_email_deliveries_lease",
        ),
        sa.CheckConstraint(
            "failure_code ~ '^[a-zA-Z0-9_-]+$'",
            name="ck_wallet_invoice_email_deliveries_failure",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'processing', 'retry_scheduled', 'accepted', 'delivered', "
            "'failed', 'delivery_unknown')",
            name="ck_wallet_invoice_email_deliveries_status",
        ),
        sa.CheckConstraint(
            "btrim(idempotency_key) <> '' AND recipient_email ~ '^[^[:space:]@]+@[^[:space:]@]+$'",
            name="ck_wallet_invoice_email_deliveries_identity",
        ),
        sa.CheckConstraint(
            "(status = 'retry_scheduled') = (next_retry_at IS NOT NULL)",
            name="ck_wallet_invoice_email_deliveries_retry",
        ),
        sa.CheckConstraint(
            "status NOT IN ('accepted', 'delivered') OR accepted_at IS NOT NULL",
            name="ck_wallet_invoice_email_deliveries_accepted",
        ),
        sa.CheckConstraint(
            "(status = 'delivered') = (delivered_at IS NOT NULL) AND delivered_at >= accepted_at",
            name="ck_wallet_invoice_email_deliveries_delivered",
        ),
    )
    op.create_index("ix_wallet_invoice_email_deliveries_status_next_retry_at", "wallet_invoice_email_deliveries", ["status", "next_retry_at"])
    op.create_index("ix_wallet_invoice_email_deliveries_status_lease_expires_at", "wallet_invoice_email_deliveries", ["status", "lease_expires_at"])
    op.create_index("ix_wallet_invoice_email_deliveries_invoice_id", "wallet_invoice_email_deliveries", ["invoice_id"])


    # Keep scoped numbers meaningful even after an issuer changes series.
    op.execute("""
        CREATE FUNCTION fn_wallet_invoice_scope() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF (NEW.issuer_scope, NEW.series, NEW.period) IS DISTINCT FROM
               (OLD.issuer_scope, OLD.series, OLD.period) OR NEW.last_value < OLD.last_value THEN
                RAISE EXCEPTION 'Invalid sequence change' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER trg_wallet_invoice_scope BEFORE UPDATE ON wallet_invoice_sequences
        FOR EACH ROW EXECUTE FUNCTION fn_wallet_invoice_scope();
    """)
    # Component amounts use decimal strings, matching the presentation JSON.
    op.execute("""
        CREATE FUNCTION fn_wallet_invoice_validate() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            component jsonb;
            component_sum numeric := 0;
        BEGIN
            IF OLD.status = 'issued' THEN
                RAISE EXCEPTION 'Issued invoices are immutable' USING ERRCODE = '23514';
            END IF;
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            IF NEW.tax_components IS NOT NULL THEN
                FOR component IN SELECT value FROM jsonb_array_elements(NEW.tax_components) LOOP
                    IF (jsonb_typeof(component->'name') = 'string'
                        AND btrim(component->>'name') <> ''
                        AND jsonb_typeof(component->'amount') = 'string'
                        AND component->>'amount' ~ '^[0-9]{1,16}([.][0-9]{1,2})?$') IS NOT TRUE THEN
                        RAISE EXCEPTION 'Invalid tax component' USING ERRCODE = '23514';
                    END IF;
                    component_sum := component_sum + (component->>'amount')::numeric;
                END LOOP;
                IF component_sum <> NEW.total_tax THEN
                    RAISE EXCEPTION 'Tax component total mismatch' USING ERRCODE = '23514';
                END IF;
            END IF;
            IF EXISTS (SELECT FROM jsonb_array_elements(NEW.line_items) WHERE value = '{}'::jsonb) THEN
                RAISE EXCEPTION 'Empty line item' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER trg_wallet_invoice_validate BEFORE INSERT OR UPDATE OR DELETE ON wallet_invoices
        FOR EACH ROW EXECUTE FUNCTION fn_wallet_invoice_validate();
    """)
    op.execute("""
        CREATE FUNCTION fn_wallet_invoice_archive() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status = 'ready' THEN
                RAISE EXCEPTION 'Archived PDFs are immutable' USING ERRCODE = '23514';
            END IF;
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            IF NEW.status = 'ready' AND NOT EXISTS (
                SELECT FROM wallet_invoices WHERE id = NEW.invoice_id AND status = 'issued'
                    AND template_version = NEW.template_version
            ) THEN
                RAISE EXCEPTION 'Archive requires matching issued invoice' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER trg_wallet_invoice_archive BEFORE INSERT OR UPDATE OR DELETE
        ON wallet_invoice_documents FOR EACH ROW EXECUTE FUNCTION fn_wallet_invoice_archive();
    """)
    op.execute("""
        CREATE FUNCTION fn_wallet_invoice_delivery() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (SELECT FROM wallet_invoice_documents
                           WHERE id = NEW.document_id AND status = 'ready') THEN
                RAISE EXCEPTION 'Delivery requires archived PDF' USING ERRCODE = '23514';
            END IF;
            IF OLD.status = 'delivery_unknown' AND NEW.status NOT IN
               ('delivery_unknown', 'accepted', 'delivered', 'failed') THEN
                RAISE EXCEPTION 'Reconcile unknown submission first' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER trg_wallet_invoice_delivery BEFORE INSERT OR UPDATE
        ON wallet_invoice_email_deliveries FOR EACH ROW EXECUTE FUNCTION fn_wallet_invoice_delivery();
    """)


def downgrade() -> None:
    # Dropping each table also removes its own trigger.
    op.drop_table("wallet_invoice_email_deliveries")
    op.execute("DROP FUNCTION fn_wallet_invoice_delivery()")
    op.drop_table("wallet_invoice_documents")
    op.execute("DROP FUNCTION fn_wallet_invoice_archive()")
    op.drop_table("wallet_invoices")
    op.execute("DROP FUNCTION fn_wallet_invoice_validate()")
    op.drop_table("wallet_invoice_sequences")
    op.execute("DROP FUNCTION fn_wallet_invoice_scope()")
    op.drop_constraint("uq_outbox_events_deduplication_key", "outbox_events", type_="unique")
    op.drop_column("outbox_events", "deduplication_key")
    op.drop_constraint("uq_coin_purchases_id_user", "coin_purchases", type_="unique")
