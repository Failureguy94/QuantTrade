"""fx rates, position book cost, trade fx rate

Revision ID: c7e3f1a9d2b4
Revises: b4d1e7a2c9f3
Create Date: 2026-12-05 18:00:00.000000
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = 'c7e3f1a9d2b4'
down_revision: Union[str, None] = 'b4d1e7a2c9f3'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table('fx_rates',
    sa.Column('base_currency', sa.String(length=3), nullable=False),
    sa.Column('quote_currency', sa.String(length=3), nullable=False),
    sa.Column('rate', sa.Numeric(precision=24, scale=10), nullable=False),
    sa.Column('source', sa.String(length=32), nullable=False),
    sa.Column('observed_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('now()'), nullable=False),
    sa.Column('id', sa.UUID(), nullable=False),
    sa.CheckConstraint('rate > 0', name='ck_fx_rates_positive_rate'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('base_currency', 'quote_currency', 'observed_at', name='uq_fx_rates_pair_observed')
    )

    op.add_column('trades', sa.Column('fx_rate', sa.Numeric(precision=24, scale=10), server_default='1', nullable=False))
    op.create_check_constraint('ck_trade_positive_fx_rate', 'trades', 'fx_rate > 0')

    # Until now every position was in its portfolio's currency, and the ledger
    # holds each position's exact cost: take book_cost from there.
    op.add_column('positions', sa.Column('book_cost', sa.Numeric(precision=24, scale=8), nullable=True))
    op.execute(
        """
        UPDATE positions AS p SET book_cost = COALESCE(
            (SELECT sum(e.amount) FROM ledger_entries AS e
             WHERE e.portfolio_id = p.portfolio_id
               AND e.instrument_id = p.instrument_id
               AND e.account IN ('SECURITIES', 'SHORT_POSITIONS')),
            round(p.quantity * p.average_price, 8))
        """
    )
    op.alter_column('positions', 'book_cost', nullable=False)


def downgrade() -> None:
    op.drop_column('positions', 'book_cost')
    op.drop_constraint('ck_trade_positive_fx_rate', 'trades', type_='check')
    op.drop_column('trades', 'fx_rate')
    op.drop_table('fx_rates')
