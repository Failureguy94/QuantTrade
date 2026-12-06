"""Exchange rates: provider lookups, the inverse pair, the stored fallback."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.market_data.exceptions import ProviderConnectionError
from app.market_data.synthetic import SyntheticProvider
from app.models.market_data import FxRate
from app.trading.fx import FxService, FxUnavailableError
from helpers import FakeProvider, make_bars

D = Decimal


async def stored(db: AsyncSession) -> list[tuple[str, str, Decimal]]:
    rows = (await db.execute(select(FxRate))).scalars().all()
    return [(row.base_currency, row.quote_currency, row.rate) for row in rows]


async def test_same_currency_needs_no_provider(db_session: AsyncSession):
    rate = await FxService(db_session, FakeProvider()).get_rate("usd", "USD")
    assert (rate.rate, rate.source) == (1, "IDENTITY")


async def test_direct_pair_is_fetched_and_recorded(db_session: AsyncSession):
    provider = FakeProvider()
    provider.set_fx("EUR", "USD", "1.08")
    rate = await FxService(db_session, provider).get_rate("EUR", "USD")
    assert (rate.base_currency, rate.quote_currency, rate.rate) == ("EUR", "USD", D("1.08"))
    assert rate.source == "YAHOO"
    assert await stored(db_session) == [("EUR", "USD", D("1.08"))]


async def test_inverse_pair_is_used_when_the_direct_one_is_missing(db_session: AsyncSession):
    provider = FakeProvider()
    provider.set_fx("USD", "INR", "80")  # only USDINR=X is quoted
    rate = await FxService(db_session, provider).get_rate("INR", "USD")
    assert rate.rate == D("0.0125")
    # Stored as the provider quoted it.
    assert await stored(db_session) == [("USD", "INR", D("80"))]


async def test_one_row_per_pair_and_day(db_session: AsyncSession):
    provider = FakeProvider()
    service = FxService(db_session, provider)
    provider.set_fx("EUR", "USD", "1.08")
    await service.get_rate("EUR", "USD")
    provider.set_fx("EUR", "USD", "1.09")  # the day's bar moves
    await service.get_rate("EUR", "USD")
    assert await stored(db_session) == [("EUR", "USD", D("1.09"))]


async def test_cached_rates_are_reused(db_session: AsyncSession):
    provider = FakeProvider()
    provider.set_fx("EUR", "USD", "1.08")
    service = FxService(db_session, provider)
    await service.get_rate("EUR", "USD")
    calls = provider.calls
    await service.get_rate("EUR", "USD")
    assert provider.calls == calls


async def test_stored_rate_is_used_when_the_provider_is_down(db_session: AsyncSession):
    provider = FakeProvider()
    provider.set_fx("USD", "INR", "80")
    await FxService(db_session, provider).get_rate("USD", "INR")

    FxService.clear_cache()
    provider.error = ProviderConnectionError("offline", provider="YAHOO")
    service = FxService(db_session, provider)
    forward = await service.get_rate("USD", "INR")
    inverse = await service.get_rate("INR", "USD")
    assert (forward.rate, forward.source) == (D("80"), "STORE")
    assert (inverse.rate, inverse.source) == (D("0.0125"), "STORE")


async def test_stale_or_missing_rates_are_refused(db_session: AsyncSession):
    provider = FakeProvider()
    service = FxService(db_session, provider, max_age_days=7)
    with pytest.raises(FxUnavailableError, match="No GBP/USD exchange rate"):
        await service.get_rate("GBP", "USD")

    db_session.add(
        FxRate(
            base_currency="GBP",
            quote_currency="USD",
            rate=D("1.27"),
            source="YAHOO",
            observed_at=datetime.now(UTC) - timedelta(days=30),
        )
    )
    await db_session.flush()
    with pytest.raises(FxUnavailableError, match="older than the 7-day limit"):
        await service.get_rate("GBP", "USD")


async def test_history_is_inverted_from_the_inverse_pair(db_session: AsyncSession):
    provider = FakeProvider()
    end = datetime.now(UTC)
    provider.history["USDINR=X"] = make_bars([80.0, 82.0, 84.0], end=end.date(), currency="INR")
    history = await FxService(db_session, provider).history(
        "INR", "USD", end - timedelta(days=10), end
    )
    assert sorted(history.values(), reverse=True) == [
        D("0.0125"),
        D("0.0121951220"),
        D("0.0119047619"),
    ]
    assert await db_session.scalar(select(func.count()).select_from(FxRate)) == 0  # not stored


async def test_synthetic_rates_are_plausible_and_repeatable(db_session: AsyncSession):
    provider = SyntheticProvider()
    assert provider.fx_symbol("INR", "USD") == "INRUSD=X"
    assert provider.fx_symbol("XYZ", "USD") is None
    first = await FxService(db_session, provider).get_rate("USD", "INR")
    FxService.clear_cache()
    again = await FxService(db_session, provider).get_rate("USD", "INR")
    assert first.rate == again.rate
    assert 40 < first.rate < 170  # about 83, after a random walk with low volatility
