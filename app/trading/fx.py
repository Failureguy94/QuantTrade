"""Exchange rates for converting trades and valuations into a portfolio's currency.

A rate is the close of the most recent daily bar of the currency pair from the
market data provider (Yahoo: ``INRUSD=X``). If the provider has no bars for the
pair as asked, the inverse pair is tried and inverted. Every rate fetched is
written to ``fx_rates``, and when the provider cannot be reached the newest
stored rate is used, provided it is recent enough. Rates are cached in memory
for the same TTL as quotes.
"""

import logging
import time
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import ClassVar

from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.market_data.base import MarketDataProvider
from app.market_data.exceptions import MarketDataError
from app.market_data.types import OHLCVRecord, PriceAdjustmentMode
from app.models.market_data import FxRate as FxRateRow

logger = logging.getLogger(__name__)

RATE_QUANTUM = Decimal("0.0000000001")  # NUMERIC(24, 10)
PROVIDER_LOOKBACK_DAYS = 10
ONE = Decimal("1")


class FxUnavailableError(Exception):
    """No sufficiently recent exchange rate exists for the pair."""


@dataclass(frozen=True)
class FxRate:
    """``rate`` units of ``quote_currency`` buy one unit of ``base_currency``."""

    base_currency: str
    quote_currency: str
    rate: Decimal
    as_of: datetime
    source: str


def _invert(rate: Decimal) -> Decimal:
    return (ONE / rate).quantize(RATE_QUANTUM)


class FxService:
    _cache: ClassVar[dict[tuple[str, str], tuple[float, FxRate]]] = {}

    def __init__(
        self,
        db: AsyncSession,
        provider: MarketDataProvider,
        *,
        ttl_seconds: int | None = None,
        max_age_days: int | None = None,
    ) -> None:
        self.db = db
        self.provider = provider
        self.ttl_seconds = settings.quote_cache_ttl_seconds if ttl_seconds is None else ttl_seconds
        self.max_age = timedelta(
            days=settings.quote_max_age_days if max_age_days is None else max_age_days
        )

    @classmethod
    def clear_cache(cls) -> None:
        cls._cache.clear()

    async def get_rate(self, base_currency: str, quote_currency: str) -> FxRate:
        """Price of one ``base_currency`` in ``quote_currency``, or ``FxUnavailableError``."""
        base, quote = base_currency.upper(), quote_currency.upper()
        now = datetime.now(UTC)
        if base == quote:
            return FxRate(base, quote, ONE, now, "IDENTITY")
        cached = self._cache.get((base, quote))
        if cached is not None and time.monotonic() - cached[0] < self.ttl_seconds:
            return cached[1]

        rate = await self._from_provider(base, quote, now)
        if rate is None:
            rate = await self._from_store(base, quote)
        if rate is None:
            raise FxUnavailableError(f"No {base}/{quote} exchange rate is available")
        if now - rate.as_of > self.max_age:
            raise FxUnavailableError(
                f"Latest {base}/{quote} rate is from {rate.as_of.date()}, older than the "
                f"{self.max_age.days}-day limit"
            )
        if rate.source != "STORE":
            self._cache[(base, quote)] = (time.monotonic(), rate)
        return rate

    async def history(
        self, base_currency: str, quote_currency: str, start: datetime, end: datetime
    ) -> dict[date, Decimal]:
        """Daily closing rates between ``start`` and ``end``, by date. Not stored."""
        base, quote = base_currency.upper(), quote_currency.upper()
        if base == quote:
            raise ValueError("history needs two different currencies")
        found = await self._fetch(base, quote, start, end)
        if found is None:
            raise FxUnavailableError(f"No {base}/{quote} rate history is available")
        bars, inverted = found
        return {
            bar.timestamp.date(): _invert(bar.close) if inverted else bar.close for bar in bars
        }

    # ------------------------------------------------------------------ sources
    async def _fetch(
        self, base: str, quote: str, start: datetime, end: datetime
    ) -> tuple[list[OHLCVRecord], bool] | None:
        """Usable bars for the pair, trying the inverse pair second. The flag says
        whether the bars are of the inverse pair."""
        for pair, inverted in (((base, quote), False), ((quote, base), True)):
            symbol = self.provider.fx_symbol(*pair)
            if symbol is None:
                continue
            try:
                bars = await self.provider.fetch_historical_bars(
                    provider_symbol=symbol,
                    start=start,
                    end=end,
                    interval="1d",
                    adjustment_mode=PriceAdjustmentMode.RAW,
                    currency=pair[1],
                )
            except MarketDataError as exc:
                logger.info("FX fetch failed for %s: %s", symbol, exc)
                continue
            except Exception:  # noqa: BLE001 - a provider bug must not take trading down
                logger.exception("Unexpected provider error fetching %s", symbol)
                continue
            usable = [bar for bar in bars if bar.close.is_finite() and bar.close > 0]
            if usable:
                return sorted(usable, key=lambda bar: bar.timestamp), inverted
        return None

    async def _from_provider(self, base: str, quote: str, now: datetime) -> FxRate | None:
        found = await self._fetch(
            base, quote, now - timedelta(days=PROVIDER_LOOKBACK_DAYS), now + timedelta(days=1)
        )
        if found is None:
            return None
        bars, inverted = found
        latest = bars[-1]
        stored_base, stored_quote = (quote, base) if inverted else (base, quote)
        stored_rate = latest.close.quantize(RATE_QUANTUM)
        await self._store(stored_base, stored_quote, stored_rate, latest.timestamp)
        return FxRate(
            base,
            quote,
            _invert(stored_rate) if inverted else stored_rate,
            latest.timestamp,
            self.provider.name,
        )

    async def _store(self, base: str, quote: str, rate: Decimal, observed_at: datetime) -> None:
        stmt = insert(FxRateRow).values(
            base_currency=base,
            quote_currency=quote,
            rate=rate,
            source=self.provider.name,
            observed_at=observed_at,
        )
        stmt = stmt.on_conflict_do_update(
            constraint="uq_fx_rates_pair_observed",
            set_={"rate": stmt.excluded.rate, "source": stmt.excluded.source},
        )
        await self.db.execute(stmt)

    async def _from_store(self, base: str, quote: str) -> FxRate | None:
        row = (
            await self.db.execute(
                select(FxRateRow)
                .where(
                    or_(
                        (FxRateRow.base_currency == base) & (FxRateRow.quote_currency == quote),
                        (FxRateRow.base_currency == quote) & (FxRateRow.quote_currency == base),
                    )
                )
                .order_by(FxRateRow.observed_at.desc())
                .limit(1)
            )
        ).scalar_one_or_none()
        if row is None:
            return None
        rate = row.rate if row.base_currency == base else _invert(row.rate)
        return FxRate(base, quote, rate, row.observed_at, "STORE")
