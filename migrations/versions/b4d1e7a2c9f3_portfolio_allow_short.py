"""portfolio allow_short flag

Revision ID: b4d1e7a2c9f3
Revises: 6c802b750eb8
Create Date: 2026-12-05 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'b4d1e7a2c9f3'
down_revision: Union[str, None] = '6c802b750eb8'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # A constant server default: Postgres adds the column without rewriting the table.
    op.add_column(
        'portfolios',
        sa.Column('allow_short', sa.Boolean(), server_default=sa.text('false'), nullable=False),
    )


def downgrade() -> None:
    op.drop_column('portfolios', 'allow_short')
