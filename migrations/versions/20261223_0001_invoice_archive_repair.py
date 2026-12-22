"""Allow an audited re-render of an archived invoice PDF whose file was lost.

Archived documents stay immutable, with one exception: a 'ready' document may
go back to 'failed' (failure_code archive_missing) when, in the same
transaction, the operator set app.wallet_invoice_archive_repair to the
document's ID and recorded the lost file in wallet_invoice_archive_repairs.
The invoice itself (number, amounts, buyer, seller) never changes.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261223_0001"
down_revision: Union[str, Sequence[str], None] = "20261222_0002"
branch_labels = None
depends_on = None

_ORIGINAL = """
    CREATE OR REPLACE FUNCTION fn_wallet_invoice_archive() RETURNS trigger LANGUAGE plpgsql AS $$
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
"""


def upgrade() -> None:
    op.create_table(
        "wallet_invoice_archive_repairs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True,
                  server_default=sa.text("gen_random_uuid()")),
        sa.Column("document_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("invoice_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("lost_object_key", sa.String(512), nullable=False),
        sa.Column("lost_sha256", sa.String(64), nullable=False),
        sa.Column("reason", sa.String(64), nullable=False),
        sa.Column("operator_identity", sa.String(255), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.ForeignKeyConstraint(["document_id"], ["wallet_invoice_documents.id"]),
        sa.ForeignKeyConstraint(["invoice_id"], ["wallet_invoices.id"]),
        sa.CheckConstraint("reason ~ '^[a-z0-9_]+$'", name="ck_wallet_invoice_archive_repairs_reason"),
    )
    op.execute("""
        CREATE OR REPLACE FUNCTION fn_wallet_invoice_archive() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.status = 'ready' THEN
                IF TG_OP = 'UPDATE'
                   AND NEW.status = 'failed' AND NEW.failure_code = 'archive_missing'
                   AND NEW.next_retry_at IS NOT NULL
                   AND NEW.invoice_id = OLD.invoice_id
                   AND NEW.template_version = OLD.template_version
                   AND current_setting('app.wallet_invoice_archive_repair', true) = OLD.id::text
                   AND EXISTS (
                       SELECT FROM wallet_invoice_archive_repairs
                       WHERE document_id = OLD.id AND lost_sha256 = OLD.sha256
                         AND created_at = now()
                   )
                THEN
                    RETURN NEW;
                END IF;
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
    """)


def downgrade() -> None:
    op.execute(_ORIGINAL)
    op.drop_table("wallet_invoice_archive_repairs")
