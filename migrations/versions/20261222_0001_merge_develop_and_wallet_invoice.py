"""Merge develop and wallet invoice migration histories."""

from typing import Sequence, Union


revision: str = "20261222_0001"
down_revision: Union[str, Sequence[str], None] = (
    "20261221_0005",
    "e7b4c2a91d63",
)
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
