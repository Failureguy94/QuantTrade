"""Record the reference bar of each trade, for volume-limited partial fills.

Revision ID: d2f8a4c6b1e9
Revises: c7e3f1a9d2b4
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "d2f8a4c6b1e9"
down_revision: str | None = "c7e3f1a9d2b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("trades", sa.Column("quote_as_of", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("trades", "quote_as_of")
