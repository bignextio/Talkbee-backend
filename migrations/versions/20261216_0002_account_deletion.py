"""Superseded account deletion migration (kept so its revision ID still resolves).

PR #78 shipped this revision to main with its own account deletion tables
and users columns. Account deletion now follows #76
(43c4246db0d1_add_account_deletion_and_recovery_fields), and the website
email-code flow stores its codes in Redis, so this revision does nothing
on new databases. Databases that already ran the original version keep its
leftover objects; 20261218_0001 makes the schema consistent for both.

Revision ID: 20261216_0002
Revises: 20261216_0001
Create Date: 2026-12-16
"""

from typing import Sequence, Union

revision: str = "20261216_0002"
down_revision: Union[str, Sequence[str], None] = "20261216_0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
