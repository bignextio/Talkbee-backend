"""Add guarded invoice email reconciliation audit."""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261222_0002"
down_revision: Union[str, Sequence[str], None] = "20261222_0001"
branch_labels = None
depends_on = None

def upgrade() -> None:
    op.create_table(
        "wallet_invoice_email_reconciliations",
        sa.Column("id", postgresql.UUID(as_uuid=True), server_default=sa.text("gen_random_uuid()"), primary_key=True),
        sa.Column("delivery_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("invoice_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("operator_identity", sa.String(255), nullable=False),
        sa.Column("outcome", sa.String(32), nullable=False),
        sa.Column("reason", sa.String(2000), nullable=False),
        sa.Column("evidence", sa.String(4000), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["delivery_id"], ["wallet_invoice_email_deliveries.id"]),
        sa.ForeignKeyConstraint(["invoice_id"], ["wallet_invoices.id"]),
        sa.CheckConstraint("outcome IN ('confirmed_submission', 'confirmed_non_submission', 'unresolved')", name="ck_wallet_invoice_reconciliation_outcome"),
    )
    op.execute("""
        CREATE OR REPLACE FUNCTION fn_wallet_invoice_delivery() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (SELECT FROM wallet_invoice_documents WHERE id = NEW.document_id AND status = 'ready') THEN
                RAISE EXCEPTION 'Delivery requires archived PDF' USING ERRCODE = '23514';
            END IF;
            IF OLD.status = 'delivery_unknown' AND NEW.status = 'pending' AND NOT EXISTS (
                SELECT FROM wallet_invoice_email_reconciliations
                WHERE delivery_id = OLD.id AND invoice_id = OLD.invoice_id
                  AND outcome = 'confirmed_non_submission'
            ) THEN
                RAISE EXCEPTION 'Reconcile unknown submission first' USING ERRCODE = '23514';
            END IF;
            IF OLD.status = 'delivery_unknown' AND NEW.status NOT IN ('delivery_unknown', 'accepted', 'delivered', 'failed', 'pending') THEN
                RAISE EXCEPTION 'Reconcile unknown submission first' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END $$;
    """)

def downgrade() -> None:
    op.execute("""CREATE OR REPLACE FUNCTION fn_wallet_invoice_delivery() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NOT EXISTS (SELECT FROM wallet_invoice_documents WHERE id = NEW.document_id AND status = 'ready') THEN
        RAISE EXCEPTION 'Delivery requires archived PDF' USING ERRCODE = '23514';
      END IF;
      IF OLD.status = 'delivery_unknown' AND NEW.status NOT IN ('delivery_unknown', 'accepted', 'delivered', 'failed') THEN
        RAISE EXCEPTION 'Reconcile unknown submission first' USING ERRCODE = '23514';
      END IF;
      RETURN NEW;
    END $$;""")
    op.drop_table("wallet_invoice_email_reconciliations")
