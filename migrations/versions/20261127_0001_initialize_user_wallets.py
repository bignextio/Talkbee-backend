"""Initialize zero-balance wallets for users without one."""
from typing import Sequence, Union

from alembic import op


revision: str = "20261127_0001"
down_revision: Union[str, Sequence[str], None] = "22a8c1ad9a59"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # The wallet trigger requires a zero opening balance. Existing balances and
    # ledger entries are left untouched; ON CONFLICT makes this safe to rerun.
    op.execute(
        """
        INSERT INTO wallets (id, user_id, balance_coins)
        SELECT gen_random_uuid(), users.id, 0
        FROM users
        WHERE NOT EXISTS (
            SELECT 1 FROM wallets WHERE wallets.user_id = users.id
        )
        ON CONFLICT (user_id) DO NOTHING
        """
    )


def downgrade() -> None:
    # Do not delete initialized wallets: they may have acquired ledger entries
    # or balances after this migration ran.
    pass
