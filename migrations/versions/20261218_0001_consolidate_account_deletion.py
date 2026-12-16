"""Consolidate account deletion into one migration head.

Joins #76's chain (7d4a0c83e1bf) with the superseded 20261216_0002 revision,
which production may already have applied from main. The website email-code
flow keeps its codes and rate limits in Redis (AccountDeletionOTPStore), so
no OTP table is needed and this revision changes no schema. Tables and
columns left behind by the original 20261216_0002 (account_deletion_otps,
account_deletion_events, account_deletion_rate_hits, users.deletion_source,
users.purge_after, users.legal_hold) are left in place and unused.

Revision ID: 20261218_0001
Revises: 7d4a0c83e1bf, 20261216_0002
Create Date: 2026-12-18
"""

from typing import Sequence, Union

revision: str = "20261218_0001"
down_revision: Union[str, Sequence[str], None] = ("7d4a0c83e1bf", "20261216_0002")
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
