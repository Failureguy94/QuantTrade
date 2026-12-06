"""Corporate actions (dividends and splits) and their application to portfolios.

Revision ID: e5b9c3d7a2f1
Revises: d2f8a4c6b1e9
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "e5b9c3d7a2f1"
down_revision: str | None = "d2f8a4c6b1e9"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "corporate_actions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "instrument_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("instruments.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("ex_date", sa.Date(), nullable=False),
        sa.Column("value", sa.Numeric(24, 10), nullable=False),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint(
            "instrument_id", "kind", "ex_date", name="uq_corporate_actions_instrument_kind_date"
        ),
        sa.CheckConstraint("value > 0", name="ck_corporate_actions_positive_value"),
        sa.CheckConstraint("kind IN ('DIVIDEND', 'SPLIT')", name="ck_corporate_actions_kind"),
    )
    op.create_table(
        "corporate_action_entries",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "portfolio_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("portfolios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "corporate_action_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("corporate_actions.id", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("quantity", sa.Numeric(24, 8), nullable=False),
        sa.Column("amount", sa.Numeric(24, 8), nullable=False),
        sa.Column("fx_rate", sa.Numeric(24, 10), nullable=False),
        sa.Column(
            "ledger_transaction_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("ledger_transactions.id", ondelete="RESTRICT"),
            nullable=True,
        ),
        sa.Column(
            "applied_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.UniqueConstraint(
            "portfolio_id", "corporate_action_id", name="uq_corporate_action_entries_once"
        ),
    )


def downgrade() -> None:
    op.drop_table("corporate_action_entries")
    op.drop_table("corporate_actions")
