"""Market data persistence models."""

import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Numeric,
    String,
    UniqueConstraint,
    func,
)
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.db.base import Base, UUIDPrimaryKey


class MarketDataCandle(UUIDPrimaryKey, Base):
    """
    Normalized historical OHLCV bar representation.
    
    Guarantees:
    - Accurate financial price precision using Numeric(20, 6).
    - Large volume storage using BigInteger (64-bit int).
    - Timezone-aware UTC timestamp.
    - Deduplication via composite unique constraint on:
      (instrument_id, interval, adjustment_mode, timestamp).
    - Traceability metadata: provider, retrieval_time, adjustment_mode.
    """
    __tablename__ = "market_data_candles"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id",
            "interval",
            "adjustment_mode",
            "timestamp",
            name="uq_candle_inst_intv_adj_ts",
        ),
        Index(
            "ix_candles_query",
            "instrument_id",
            "interval",
            "adjustment_mode",
            "timestamp",
        ),
        CheckConstraint("high >= low", name="ck_candle_high_ge_low"),
        CheckConstraint("open >= low AND open <= high", name="ck_candle_open_within_range"),
        CheckConstraint("close >= low AND close <= high", name="ck_candle_close_within_range"),
        CheckConstraint(
            "open > 0 AND high > 0 AND low > 0 AND close > 0",
            name="ck_candle_positive_prices",
        ),
        CheckConstraint("volume >= 0", name="ck_candle_non_negative_volume"),
    )

    instrument_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("instruments.id", ondelete="CASCADE"),
        nullable=False,
    )
    timestamp: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    open: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    high: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    low: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    close: Mapped[Decimal] = mapped_column(Numeric(20, 6), nullable=False)
    adjusted_close: Mapped[Decimal | None] = mapped_column(Numeric(20, 6), nullable=True)
    volume: Mapped[int] = mapped_column(BigInteger, nullable=False)

    currency: Mapped[str] = mapped_column(String(3), nullable=False)
    interval: Mapped[str] = mapped_column(String(16), nullable=False)
    adjustment_mode: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="SPLIT_AND_DIVIDEND",
    )
    provider: Mapped[str] = mapped_column(String(64), nullable=False)
    retrieval_time: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        server_default=func.now(),
        nullable=False,
    )

    instrument = relationship("Instrument", backref="candles")


class FxRate(UUIDPrimaryKey, Base):
    """Daily exchange rate: ``rate`` units of ``quote_currency`` per one unit of
    ``base_currency`` (EUR/USD 1.08 means one euro costs 1.08 dollars).

    Written whenever a rate is fetched for a trade or a valuation, so every rate
    the system used can be traced, and read back when the provider is unreachable.
    One row per pair and bar; the bar's rate is updated while it is still forming.
    """

    __tablename__ = "fx_rates"
    __table_args__ = (
        UniqueConstraint(
            "base_currency", "quote_currency", "observed_at", name="uq_fx_rates_pair_observed"
        ),
        CheckConstraint("rate > 0", name="ck_fx_rates_positive_rate"),
    )

    base_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    quote_currency: Mapped[str] = mapped_column(String(3), nullable=False)
    rate: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    observed_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )



class CorporateAction(UUIDPrimaryKey, Base):
    """A dividend or split of an instrument, as reported by the provider.

    ``value`` is the cash per share paid, in the instrument's currency and as it was
    paid (not adjusted for later splits), or the split ratio: new shares per old
    share. Applied to paper positions held on ``ex_date`` (ADR-025).
    """

    __tablename__ = "corporate_actions"
    __table_args__ = (
        UniqueConstraint(
            "instrument_id", "kind", "ex_date", name="uq_corporate_actions_instrument_kind_date"
        ),
        CheckConstraint("value > 0", name="ck_corporate_actions_positive_value"),
        CheckConstraint("kind IN ('DIVIDEND', 'SPLIT')", name="ck_corporate_actions_kind"),
    )

    instrument_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("instruments.id", ondelete="CASCADE"), nullable=False
    )
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    ex_date: Mapped[date] = mapped_column(Date, nullable=False)
    value: Mapped[Decimal] = mapped_column(Numeric(24, 10), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
