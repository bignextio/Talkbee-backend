"""create languages table and seed default languages

Revision ID: 20261212_0002
Revises: 20261212_0001
Create Date: 2026-12-12
"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "20261212_0002"
down_revision: Union[str, Sequence[str], None] = "20261212_0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


SEED_LANGUAGES = [
    {"code": "en", "name": "English", "native_name": "English", "sort_order": 10},
    {"code": "ml", "name": "Malayalam", "native_name": "മലയാളം", "sort_order": 20},
    {"code": "kn", "name": "Kannada", "native_name": "ಕನ್ನಡ", "sort_order": 30},
    {"code": "hi", "name": "Hindi", "native_name": "हिन्दी", "sort_order": 40},
    {"code": "ta", "name": "Tamil", "native_name": "தமிழ்", "sort_order": 50},
    {"code": "te", "name": "Telugu", "native_name": "తెలుగు", "sort_order": 60},
]


def upgrade() -> None:
    languages = op.create_table(
        "languages",
        sa.Column("code", sa.String(length=10), primary_key=True),
        sa.Column("name", sa.String(length=100), nullable=False),
        sa.Column("native_name", sa.String(length=100), nullable=False),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_languages_active_sort", "languages", ["is_active", "sort_order"])
    op.bulk_insert(languages, SEED_LANGUAGES)


def downgrade() -> None:
    op.drop_index("ix_languages_active_sort", table_name="languages")
    op.drop_table("languages")
