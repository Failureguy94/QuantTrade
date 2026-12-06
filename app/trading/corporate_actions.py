"""Dividends and splits on paper positions (ADR-025).

Corporate actions are fetched from the market data provider for every instrument a
portfolio has traded and stored in ``corporate_actions``. Each is then applied once
to every portfolio that held the instrument at the start of the ex-date (midnight
in the exchange's time zone), worked out from the portfolio's trades, so a position
sold since still receives a dividend it was entitled to:

* a **dividend** credits cash with quantity x amount per share, converted into the
  portfolio's currency at the current exchange rate, through the ``DIVIDENDS``
  ledger account. A short position pays it instead, as a short seller must pay the
  lender;
* a **split** multiplies the shares held on the ex-date by the ratio. The position
  keeps its book cost, so its average price falls in proportion, and resting orders
  placed before the ex-date are restated in post-split shares and prices.

``corporate_action_entries`` has one row per action and portfolio, so applying
again changes nothing.
"""

import logging
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.money import ZERO, quantize
from app.market_data.base import MarketDataProvider
from app.market_data.exceptions import MarketDataError
from app.market_data.service import MarketDataService
from app.market_data.types import CorporateActionKind
from app.models.identity import Exchange, Instrument
from app.models.market_data import CorporateAction
from app.models.portfolio import (
    CorporateActionEntry,
    Order,
    OrderEvent,
    Portfolio,
    Position,
    Trade,
)
from app.trading.fx import FxService, FxUnavailableError
from app.trading.ledger import LedgerAccount, LedgerKind, Posting, post_transaction

logger = logging.getLogger(__name__)

QUANTITY_QUANTUM = Decimal("0.00000001")  # NUMERIC(24, 8)
WORKING_STATUSES = ("OPEN", "PARTIALLY_FILLED")


def _plain(number: Decimal) -> str:
    return format(number.normalize(), "f")


@dataclass(frozen=True)
class _Fill:
    executed_at: datetime
    signed_quantity: Decimal


def holding_at(
    fills: list[_Fill], splits: list[tuple[datetime, Decimal]], moment: datetime
) -> Decimal:
    """Shares held just before ``moment``: every fill before it, with each split
    that took effect in between applied to what was held at the time."""
    events: list[tuple[datetime, int, Decimal]] = [
        (fill.executed_at, 1, fill.signed_quantity) for fill in fills
    ] + [(start, 0, ratio) for start, ratio in splits]
    held = ZERO
    for when, kind, value in sorted(events, key=lambda event: (event[0], event[1])):
        if when >= moment:
            break
        held = held * value if kind == 0 else held + value
    return held.quantize(QUANTITY_QUANTUM)


class CorporateActionService:
    def __init__(
        self, db: AsyncSession, provider: MarketDataProvider, *, fx: FxService | None = None
    ) -> None:
        self.db = db
        self.provider = provider
        self.fx = fx or FxService(db, provider)
        self.market_data = MarketDataService(db, provider=provider)

    # ------------------------------------------------------------------ fetch
    async def refresh(self, instrument_id: uuid.UUID, since: date) -> int:
        """Store the instrument's actions with an ex-date from ``since`` to today.
        Returns how many were new. A provider failure is logged and skipped."""
        now = datetime.now(UTC)
        try:
            instrument = await self.market_data.get_instrument_with_relations(instrument_id)
            symbol = self.market_data.resolve_provider_symbol(instrument, self.provider)
            records = await self.provider.fetch_corporate_actions(
                symbol, datetime.combine(since, time.min, tzinfo=UTC), now
            )
        except MarketDataError as exc:
            logger.warning("Corporate actions fetch failed for %s: %s", instrument_id, exc)
            return 0
        except Exception:  # noqa: BLE001 - a provider bug must not stop the worker
            logger.exception("Unexpected error fetching corporate actions for %s", instrument_id)
            return 0

        added = 0
        for record in records:
            if record.ex_date < since:
                continue
            # The first report of an action is kept: Yahoo restates past dividends
            # after every split, but what was paid does not change.
            result = await self.db.execute(
                insert(CorporateAction)
                .values(
                    instrument_id=instrument_id,
                    kind=record.kind.value,
                    ex_date=record.ex_date,
                    value=record.value,
                    source=self.provider.name,
                )
                .on_conflict_do_nothing(constraint="uq_corporate_actions_instrument_kind_date")
                .returning(CorporateAction.id)
            )
            added += result.first() is not None
        return added

    async def refresh_for_portfolio(self, portfolio_id: uuid.UUID) -> int:
        """Refresh every instrument the portfolio has traded, from its first trade."""
        rows = (
            await self.db.execute(
                select(Order.instrument_id, func.min(Trade.executed_at))
                .join(Trade, Trade.order_id == Order.id)
                .where(Order.portfolio_id == portfolio_id)
                .group_by(Order.instrument_id)
            )
        ).all()
        added = 0
        for instrument_id, first_trade in rows:
            added += await self.refresh(instrument_id, first_trade.date() - timedelta(days=1))
        return added

    # ------------------------------------------------------------------ apply
    async def apply(self, portfolio: Portfolio) -> list[CorporateActionEntry]:
        """Apply every stored action the portfolio is due and has not had yet.

        The caller must hold the portfolio row lock.
        """
        now = datetime.now(UTC)
        fills_by_instrument: dict[uuid.UUID, list[_Fill]] = defaultdict(list)
        for instrument_id, side, quantity, executed_at in (
            await self.db.execute(
                select(Order.instrument_id, Order.side, Trade.quantity, Trade.executed_at)
                .join(Trade, Trade.order_id == Order.id)
                .where(Order.portfolio_id == portfolio.id)
                .order_by(Trade.executed_at)
            )
        ).all():
            fills_by_instrument[instrument_id].append(
                _Fill(executed_at, quantity if side == "BUY" else -quantity)
            )
        if not fills_by_instrument:
            return []

        applied = set(
            (
                await self.db.execute(
                    select(CorporateActionEntry.corporate_action_id).where(
                        CorporateActionEntry.portfolio_id == portfolio.id
                    )
                )
            ).scalars()
        )
        entries: list[CorporateActionEntry] = []
        for instrument_id, fills in fills_by_instrument.items():
            instrument, timezone = (
                await self.db.execute(
                    select(Instrument, Exchange.timezone)
                    .join(Exchange, Exchange.id == Instrument.exchange_id)
                    .where(Instrument.id == instrument_id)
                )
            ).one()
            zone = ZoneInfo(timezone)

            def ex_start(action: CorporateAction, zone: ZoneInfo = zone) -> datetime:
                return datetime.combine(action.ex_date, time.min, tzinfo=zone)

            first_fill = fills[0].executed_at
            actions = [
                action
                for action in (
                    await self.db.execute(
                        select(CorporateAction)
                        .where(CorporateAction.instrument_id == instrument_id)
                        # Splits first when both fall on one day: the dividend is
                        # then per post-split share.
                        .order_by(CorporateAction.ex_date, CorporateAction.kind.desc())
                    )
                ).scalars()
                if first_fill < ex_start(action) <= now
            ]
            splits = [
                (ex_start(action), action.value)
                for action in actions
                if action.kind == CorporateActionKind.SPLIT.value
            ]
            for action in actions:
                if action.id in applied:
                    continue
                held = holding_at(fills, splits, ex_start(action))
                if held == 0:
                    continue
                if action.kind == CorporateActionKind.SPLIT.value:
                    entry = await self._split(portfolio, instrument, action, held, ex_start(action))
                else:
                    try:
                        entry = await self._dividend(portfolio, instrument, action, held)
                    except FxUnavailableError as exc:
                        logger.warning("Dividend %s not applied yet: %s", action.id, exc)
                        continue
                self.db.add(entry)
                entries.append(entry)
        await self.db.flush()
        return entries

    async def _dividend(
        self,
        portfolio: Portfolio,
        instrument: Instrument,
        action: CorporateAction,
        held: Decimal,
    ) -> CorporateActionEntry:
        rate = await self.fx.get_rate(instrument.currency_code, portfolio.base_currency)
        amount = quantize(quantize(held * action.value) * rate.rate)
        currency = instrument.currency_code
        per_share = f"{_plain(action.value)} {currency}"
        if held > 0:
            description = (
                f"Dividend {per_share} x {_plain(held)} {instrument.symbol} "
                f"(ex {action.ex_date})"
            )
        else:
            description = (
                f"Dividend {per_share} on {_plain(-held)} {instrument.symbol} short, paid to "
                f"the lender (ex {action.ex_date})"
            )
        if currency != portfolio.base_currency:
            description += (
                f"; converted at {_plain(rate.rate)} {portfolio.base_currency}/{currency}"
            )
        transaction_id = None
        if amount != 0:
            transaction = await post_transaction(
                self.db,
                portfolio=portfolio,
                kind=LedgerKind.DIVIDEND,
                postings=[
                    Posting(LedgerAccount.CASH, amount),
                    Posting(LedgerAccount.DIVIDENDS, -amount, instrument.id),
                ],
                occurred_at=datetime.now(UTC),
                description=description,
            )
            portfolio.cash_balance += amount
            transaction_id = transaction.id
        return CorporateActionEntry(
            portfolio_id=portfolio.id,
            corporate_action_id=action.id,
            quantity=held,
            amount=amount,
            fx_rate=rate.rate,
            ledger_transaction_id=transaction_id,
        )

    async def _split(
        self,
        portfolio: Portfolio,
        instrument: Instrument,
        action: CorporateAction,
        held: Decimal,
        effective: datetime,
    ) -> CorporateActionEntry:
        ratio = action.value
        position = (
            await self.db.execute(
                select(Position)
                .where(
                    Position.portfolio_id == portfolio.id,
                    Position.instrument_id == instrument.id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        current = position.quantity if position is not None else ZERO
        # Shares traded since the ex-date are already post-split shares.
        after = (current + held * (ratio - 1)).quantize(QUANTITY_QUANTUM)
        transaction_id = None

        if position is not None and (after == 0 or (after > 0) != (current > 0)):
            # Only possible after trading through the split before it was applied:
            # the old position's cost is released and the new shares carry none.
            if position.book_cost != 0:
                account = (
                    LedgerAccount.SECURITIES if current > 0 else LedgerAccount.SHORT_POSITIONS
                )
                transaction = await post_transaction(
                    self.db,
                    portfolio=portfolio,
                    kind=LedgerKind.CORPORATE_ACTION,
                    postings=[
                        Posting(account, -position.book_cost, instrument.id),
                        Posting(LedgerAccount.REALIZED_PNL, position.book_cost),
                    ],
                    occurred_at=datetime.now(UTC),
                    description=(
                        f"{instrument.symbol} split {_plain(ratio)}-for-1 closed the position "
                        f"(ex {action.ex_date})"
                    ),
                )
                transaction_id = transaction.id
            await self.db.delete(position)
            await self.db.flush()
            position = None
            current = ZERO

        if position is not None:
            position.quantity = after
            # Same cost spread over more (or fewer) shares.
            position.average_price = quantize(position.average_price * current / after)
        elif after != 0:
            self.db.add(
                Position(
                    portfolio_id=portfolio.id,
                    instrument_id=instrument.id,
                    quantity=after,
                    average_price=ZERO,
                    book_cost=ZERO,
                )
            )

        await self._restate_orders(portfolio, instrument, action, effective)
        return CorporateActionEntry(
            portfolio_id=portfolio.id,
            corporate_action_id=action.id,
            quantity=held,
            amount=ZERO,
            fx_rate=Decimal("1"),
            ledger_transaction_id=transaction_id,
        )

    async def _restate_orders(
        self,
        portfolio: Portfolio,
        instrument: Instrument,
        action: CorporateAction,
        effective: datetime,
    ) -> None:
        """Express orders still working from before the split in post-split terms."""
        ratio = action.value
        orders = (
            await self.db.execute(
                select(Order)
                .where(
                    Order.portfolio_id == portfolio.id,
                    Order.instrument_id == instrument.id,
                    Order.status.in_(WORKING_STATUSES),
                    Order.created_at < effective,
                )
                .execution_options(populate_existing=True)
            )
        ).scalars()
        for order in orders:
            order.quantity = (order.quantity * ratio).quantize(QUANTITY_QUANTUM)
            order.filled_quantity = (order.filled_quantity * ratio).quantize(QUANTITY_QUANTUM)
            if order.limit_price is not None:
                order.limit_price = quantize(order.limit_price / ratio)
            last = await self.db.scalar(
                select(func.coalesce(func.max(OrderEvent.sequence), 0)).where(
                    OrderEvent.order_id == order.id
                )
            )
            limit = (
                f", limit {_plain(order.limit_price)}" if order.limit_price is not None else ""
            )
            self.db.add(
                OrderEvent(
                    order_id=order.id,
                    sequence=int(last or 0) + 1,
                    from_status=order.status,
                    to_status=order.status,
                    reason=(
                        f"Restated for the {_plain(ratio)}-for-1 split on {action.ex_date}: "
                        f"quantity {_plain(order.quantity)}{limit}"
                    ),
                )
            )
        await self.db.flush()
