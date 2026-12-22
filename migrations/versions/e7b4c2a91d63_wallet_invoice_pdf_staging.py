"""Temporary immutable PDF staging for archive recovery.

Do not downgrade while staged PDF recovery data exists.
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import UUID


revision = "e7b4c2a91d63"
down_revision = "9c72e4b6fa31"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "wallet_invoice_pdf_staging",
        sa.Column(
            "document_id",
            UUID(as_uuid=True),
            primary_key=True,
            nullable=False,
        ),
        sa.Column(
            "lease_token",
            UUID(as_uuid=True),
            nullable=False,
        ),
        sa.Column(
            "content", sa.LargeBinary(),
            nullable=False,
        ),
        sa.Column(
            "sha256", sa.String(64),
            nullable=False,
        ),
        sa.Column(
            "size_bytes", sa.BigInteger(),
            nullable=False,
        ),
        sa.Column(
            "template_version", sa.String(64),
            nullable=False,
        ),
        sa.Column(
            "renderer_version", sa.String(64),
            nullable=False,
        ),
        sa.Column(
            "generated_at",
            sa.DateTime(timezone=True),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["document_id"],
            ["wallet_invoice_documents.id"],
            name="fk_wallet_invoice_pdf_staging_document",
            ondelete="RESTRICT",
        ),
        sa.CheckConstraint(
            "size_bytes BETWEEN 1 AND 5242880",
            name="ck_wallet_invoice_pdf_staging_size",
        ),
        sa.CheckConstraint(
            "octet_length(content) = size_bytes",
            name="ck_wallet_invoice_pdf_staging_length",
        ),
        sa.CheckConstraint(
            "sha256 ~ '^[0-9a-f]{64}$'",
            name="ck_wallet_invoice_pdf_staging_checksum",
        ),
        sa.CheckConstraint(
            "encode(digest(content, 'sha256'), 'hex') = sha256",
            name="ck_wallet_invoice_pdf_staging_digest",
        ),
        sa.CheckConstraint(
            "substring(content from 1 for 5) = "
            "decode('255044462d', 'hex')",
            name="ck_wallet_invoice_pdf_staging_header",
        ),
        sa.CheckConstraint(
            "btrim(template_version) <> '' AND "
            "btrim(renderer_version) <> ''",
            name="ck_wallet_invoice_pdf_staging_versions",
        ),
    )

    op.execute("""
        CREATE FUNCTION fn_wallet_invoice_pdf_staging_guard()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            doc wallet_invoice_documents%ROWTYPE;
        BEGIN
            IF TG_OP = 'UPDATE' THEN
                RAISE EXCEPTION 'Staged PDFs are immutable'
                    USING ERRCODE = '23514';
            END IF;

            IF TG_OP = 'INSERT' THEN
                SELECT * INTO doc
                FROM wallet_invoice_documents
                WHERE id = NEW.document_id
                FOR UPDATE;

                IF NOT FOUND THEN
                    RAISE EXCEPTION 'Missing invoice document'
                        USING ERRCODE = '23514';
                END IF;

                IF (
                    doc.status = 'processing'
                    AND doc.lease_token IS NOT NULL
                    AND NEW.lease_token = doc.lease_token
                    AND doc.lease_expires_at > clock_timestamp()
                    AND doc.template_version = NEW.template_version
                ) IS NOT TRUE THEN
                    RAISE EXCEPTION 'Invalid PDF staging state'
                        USING ERRCODE = '23514';
                END IF;

                IF NOT EXISTS (
                    SELECT 1 FROM wallet_invoices
                    WHERE id = doc.invoice_id
                    AND status = 'issued'
                    AND template_version = NEW.template_version
                ) THEN
                    RAISE EXCEPTION 'Staging requires issued invoice'
                        USING ERRCODE = '23514';
                END IF;

                RETURN NEW;
            END IF;

            SELECT * INTO doc
            FROM wallet_invoice_documents
            WHERE id = OLD.document_id
            FOR UPDATE;

            IF NOT FOUND THEN
                RAISE EXCEPTION 'Missing invoice document'
                    USING ERRCODE = '23514';
            END IF;

            IF (
                doc.status = 'ready'
                AND doc.sha256 = OLD.sha256
                AND doc.size_bytes = OLD.size_bytes
                AND doc.template_version = OLD.template_version
                AND doc.renderer_version = OLD.renderer_version
                AND doc.generated_at = OLD.generated_at
                AND doc.mime_type = 'application/pdf'
                AND doc.object_key = (
                    'wallet-invoices/v1/'
                    || doc.invoice_id::text || '/'
                    || doc.id::text || '.pdf'
                )
            ) IS NOT TRUE THEN
                RAISE EXCEPTION 'Cannot delete recoverable PDF staging'
                    USING ERRCODE = '23514';
            END IF;

            RETURN OLD;
        END;
        $$;
    """)

    op.execute("""
        CREATE TRIGGER trg_wallet_invoice_pdf_staging_guard
        BEFORE INSERT OR UPDATE OR DELETE
        ON wallet_invoice_pdf_staging
        FOR EACH ROW
        EXECUTE FUNCTION fn_wallet_invoice_pdf_staging_guard();
    """)

    op.execute("""
        CREATE FUNCTION fn_wallet_invoice_staged_archive_guard()
        RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            staged wallet_invoice_pdf_staging%ROWTYPE;
        BEGIN
            SELECT * INTO staged
            FROM wallet_invoice_pdf_staging
            WHERE document_id = OLD.id;

            IF NOT FOUND THEN
                RETURN NEW;
            END IF;

            IF NEW.id IS DISTINCT FROM OLD.id
                OR NEW.invoice_id IS DISTINCT FROM OLD.invoice_id
                OR NEW.template_version IS DISTINCT FROM
                    OLD.template_version THEN
                RAISE EXCEPTION 'Staged document identity is immutable'
                    USING ERRCODE = '23514';
            END IF;

            IF NEW.status = 'ready' THEN
                IF (
                    OLD.status = 'processing'
                    AND OLD.lease_token IS NOT NULL
                    AND staged.lease_token = OLD.lease_token
                    AND OLD.lease_expires_at > clock_timestamp()
                    AND NEW.sha256 = staged.sha256
                    AND NEW.size_bytes = staged.size_bytes
                    AND NEW.template_version = staged.template_version
                    AND NEW.renderer_version = staged.renderer_version
                    AND NEW.generated_at = staged.generated_at
                    AND NEW.mime_type = 'application/pdf'
                    AND NEW.object_key = (
                        'wallet-invoices/v1/'
                        || NEW.invoice_id::text || '/'
                        || NEW.id::text || '.pdf'
                    )
                ) IS NOT TRUE THEN
                    RAISE EXCEPTION 'Staged archive metadata mismatch'
                        USING ERRCODE = '23514';
                END IF;
            END IF;

            RETURN NEW;
        END;
        $$;
    """)

    op.execute("""
        CREATE TRIGGER trg_wallet_invoice_staged_archive_guard
        BEFORE UPDATE ON wallet_invoice_documents
        FOR EACH ROW
        EXECUTE FUNCTION fn_wallet_invoice_staged_archive_guard();
    """)


def downgrade() -> None:
    op.execute("""
        LOCK TABLE wallet_invoice_documents
        IN ACCESS EXCLUSIVE MODE
    """)

    op.execute("""
        LOCK TABLE wallet_invoice_pdf_staging
        IN ACCESS EXCLUSIVE MODE
    """)

    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM wallet_invoice_pdf_staging
            ) THEN
                RAISE EXCEPTION
                    'Cannot downgrade with staged invoice PDFs';
            END IF;
        END;
        $$;
    """)

    op.execute("""
        DROP TRIGGER trg_wallet_invoice_staged_archive_guard
        ON wallet_invoice_documents
    """)

    op.execute(
        "DROP FUNCTION fn_wallet_invoice_staged_archive_guard()"
    )

    op.drop_table("wallet_invoice_pdf_staging")

    op.execute(
        "DROP FUNCTION fn_wallet_invoice_pdf_staging_guard()"
    )
