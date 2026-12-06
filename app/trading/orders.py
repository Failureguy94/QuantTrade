"""Paper order execution.

Scope (ADR-006): only ``PAPER`` portfolios can be traded, and nothing here talks
to a broker. Orders fill in full against a reference quote, moved against the
trader by the configured slippage and charged the configured commission.

An instrument priced in another currency than the portfolio (ADR-022) fills in
its own currency; the trade is converted into the portfolio's currency at the
latest daily exchange rate, which is recorded on the trade. Cash is held in the
portfolio's currency only.

Short selling (ADR-021) is off unless the portfolio has ``allow_short``. A short
is a negative position; its sale proceeds are credited to cash, and cash worth
(1 + ``paper_short_margin_rate``) x the short's opening value is held back as
collateral. Borrowing is free and there are no margin calls.

Order lifecycle::

    PENDING ─┬─> FILLED
             ├─> REJECTED
             └─> OPEN ─┬─> FILLED
                       ├─> CANCELLED
                       └─> REJECTED   (funds, holdings or margin gone by the time it is marketable)

Every transition is validated against ``ALLOWED_TRANSITIONS`` and appended to
``order_events``. All work for one portfolio is serialised by locking its row.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from enum import StrEnum

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.errors import ConflictError, NotFoundError, UnprocessableError
from app.core.money import ZERO, bps_to_rate, quantize
from app.models.identity import Instrument
from app.models.portfolio import Order, OrderEvent, Portfolio, Position, Trade
from app.trading.fx import FxRate, FxService, FxUnavailableError
from app.trading.ledger import LedgerAccount, LedgerKind, Posting, post_transaction
from app.trading.portfolios import (
    ACCOUNT_MODE_PAPER,
    get_owned_portfolio,
    short_collateral,
    short_margin_multiplier,
)
from app.trading.quotes import Quote, QuoteService, QuoteUnavailableError


class OrderStatus(StrEnum):
    PENDING = "PENDING"
    OPEN = "OPEN"
    PARTIALLY_FILLED = "PARTIALLY_FILLED"
    FILLED = "FILLED"
    CANCELLED = "CANCELLED"
    REJECTED = "REJECTED"


class OrderSide(StrEnum):
    BUY = "BUY"
    SELL = "SELL"


class OrderType(StrEnum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"


# PARTIALLY_FILLED is part of the model for future fill models; the paper fill
# model always fills an order in full.
ALLOWED_TRANSITIONS: dict[OrderStatus, frozenset[OrderStatus]] = {
    OrderStatus.PENDING: frozenset(
        {OrderStatus.OPEN, OrderStatus.FILLED, OrderStatus.REJECTED}
    ),
    OrderStatus.OPEN: frozenset(
        {
            OrderStatus.PARTIALLY_FILLED,
            OrderStatus.FILLED,
            OrderStatus.CANCELLED,
            OrderStatus.REJECTED,
        }
    ),
    OrderStatus.PARTIALLY_FILLED: frozenset({OrderStatus.FILLED, OrderStatus.CANCELLED}),
    OrderStatus.FILLED: frozenset(),
    OrderStatus.CANCELLED: frozenset(),
    OrderStatus.REJECTED: frozenset(),
}

CANCELLABLE = frozenset({OrderStatus.OPEN, OrderStatus.PARTIALLY_FILLED})


class InvalidOrderTransitionError(RuntimeError):
    """Code attempted a transition the state machine forbids."""


@dataclass(frozen=True)
class OrderRequest:
    instrument_id: uuid.UUID
    side: OrderSide
    order_type: OrderType
    quantity: Decimal
    limit_price: Decimal | None = None


def _rate_text(rate: Decimal) -> str:
    """An exchange rate without trailing zeros: 0.0120000000 -> '0.012'."""
    return format(rate.normalize(), "f")


def _collateral(quantity: Decimal, book_cost: Decimal) -> Decimal:
    """Cash held against a position: nothing for a long, (1 + margin) x book cost for a short."""
    if quantity >= 0:
        return ZERO
    return quantize(-book_cost * short_margin_multiplier())


@dataclass(frozen=True)
class _Fill:
    """Everything one fill changes, worked out before anything is written.

    Prices and ``*_local`` amounts are in the instrument's currency; every other
    amount is in the portfolio's base currency, converted at ``fx_rate``.
    Quantities are signed (short < 0) except ``closed`` and ``opened``, which
    split the traded quantity into the part that reduces the existing position
    and the part that grows it or opens one on the other side.
    """

    buying: bool
    quantity: Decimal
    price: Decimal
    fx_rate: Decimal
    notional_local: Decimal
    commission_local: Decimal
    notional: Decimal
    commission: Decimal
    # The position before and after.
    before: Decimal
    after: Decimal
    average_after: Decimal
    book_before: Decimal
    book_after: Decimal
    closed: Decimal
    opened: Decimal
    # Base-currency amounts for the closed and opened parts.
    released_cost: Decimal  # book cost of the closed part (signed like book_before)
    opened_notional: Decimal
    price_gain: Decimal  # realised from the price moving
    fx_gain: Decimal  # realised from the exchange rate moving

    @classmethod
    def compute(
        cls,
        position: Position | None,
        *,
        buying: bool,
        quantity: Decimal,
        price: Decimal,
        fx_rate: Decimal,
        cross_currency: bool,
        commission_rate: Decimal,
    ) -> "_Fill":
        notional_local = quantize(quantity * price)
        commission_local = quantize(notional_local * commission_rate)
        notional = quantize(notional_local * fx_rate)
        commission = quantize(commission_local * fx_rate)

        before = position.quantity if position is not None else ZERO
        average_before = position.average_price if position is not None else ZERO
        book_before = position.book_cost if position is not None else ZERO
        delta = quantity if buying else -quantity
        after = before + delta
        closed = ZERO if before == 0 or (before > 0) == buying else min(quantity, abs(before))
        opened = quantity - closed

        if after == 0:
            average_after = ZERO
        elif not opened:
            average_after = average_before  # reducing keeps the opening price
        elif closed or before == 0:
            average_after = price  # a new position, possibly on the other side
        else:
            average_after = quantize(
                (abs(before) * average_before + quantize(opened * price)) / abs(after)
            )

        closed_notional = quantize(quantize(closed * price) * fx_rate)
        opened_notional = notional - closed_notional
        if not closed:
            released_cost = ZERO
        elif after == 0 or opened:
            released_cost = book_before  # closed out: release all of it, exactly
        else:
            released_cost = quantize(book_before * closed / abs(before))

        # Realised gain on the closed part: proceeds less cost for a long, the
        # proceeds owed less the cost of buying back for a short.
        direction = 1 if before > 0 else -1
        gain = direction * closed_notional - released_cost
        if cross_currency and closed:
            # The price move, valued at today's rate; the rest is the exchange rate.
            price_gain = quantize(
                direction
                * (quantize(closed * price) - quantize(closed * average_before))
                * fx_rate
            )
        else:
            price_gain = gain

        signed_opened = opened_notional if buying else -opened_notional
        return cls(
            buying=buying,
            quantity=quantity,
            price=price,
            fx_rate=fx_rate,
            notional_local=notional_local,
            commission_local=commission_local,
            notional=notional,
            commission=commission,
            before=before,
            after=after,
            average_after=average_after,
            book_before=book_before,
            book_after=book_before - released_cost + signed_opened,
            closed=closed,
            opened=opened,
            released_cost=released_cost,
            opened_notional=opened_notional,
            price_gain=price_gain,
            fx_gain=gain - price_gain,
        )

    @property
    def cash(self) -> Decimal:
        """Change in cash, base currency."""
        if self.buying:
            return -(self.notional + self.commission)
        return self.notional - self.commission

    def postings(self, instrument_id: uuid.UUID) -> list[Posting]:
        """The balanced ledger lines for this fill."""
        lines = [Posting(LedgerAccount.FEES, self.commission)]
        if self.closed:
            account = (
                LedgerAccount.SECURITIES if self.before > 0 else LedgerAccount.SHORT_POSITIONS
            )
            lines += [
                Posting(account, -self.released_cost, instrument_id),
                Posting(LedgerAccount.REALIZED_PNL, -self.price_gain),
                Posting(LedgerAccount.FX_PNL, -self.fx_gain),
            ]
        if self.opened:
            lines.append(
                Posting(LedgerAccount.SECURITIES, self.opened_notional, instrument_id)
                if self.buying
                else Posting(LedgerAccount.SHORT_POSITIONS, -self.opened_notional, instrument_id)
            )
        lines.append(Posting(LedgerAccount.CASH, self.cash))
        return lines

    def describe(self, symbol: str, currency: str, base_currency: str) -> str:
        at = f"{self.quantity} {symbol} @ {self.price}"
        if currency != base_currency:
            at += f" {currency} ({_rate_text(self.fx_rate)} {base_currency}/{currency})"
        if self.buying:
            if self.before < 0 and self.opened:
                return f"Buy {at}: covers {self.closed} short, opens {self.opened} long"
            return f"Buy to cover {at}" if self.closed else f"Buy {at}"
        if self.before > 0 and self.opened:
            return f"Sell {at}: closes {self.closed} long, opens {self.opened} short"
        return f"Sell short {at}" if self.opened else f"Sell {at}"


class OrderService:
    def __init__(
        self,
        db: AsyncSession,
        quotes: QuoteService,
        *,
        commission_bps: Decimal | None = None,
        slippage_bps: Decimal | None = None,
        fx: FxService | None = None,
    ) -> None:
        self.db = db
        self.quotes = quotes
        self.fx = fx or FxService(db, quotes.provider)
        self.commission_rate = bps_to_rate(
            settings.paper_commission_bps if commission_bps is None else commission_bps
        )
        self.slippage_rate = bps_to_rate(
            settings.paper_slippage_bps if slippage_bps is None else slippage_bps
        )

    # ------------------------------------------------------------------ state
    async def _transition(
        self, order: Order, to_status: OrderStatus, reason: str | None = None
    ) -> None:
        current = OrderStatus(order.status)
        if to_status not in ALLOWED_TRANSITIONS[current]:
            raise InvalidOrderTransitionError(
                f"Order {order.id} cannot move from {current.value} to {to_status.value}"
            )
        order.status = to_status.value
        if to_status is OrderStatus.REJECTED:
            order.rejection_reason = reason
        await self._record_event(order, current, to_status, reason)

    async def _record_event(
        self,
        order: Order,
        from_status: OrderStatus | None,
        to_status: OrderStatus,
        reason: str | None,
    ) -> None:
        last_sequence = await self.db.scalar(
            select(func.coalesce(func.max(OrderEvent.sequence), 0)).where(
                OrderEvent.order_id == order.id
            )
        )
        self.db.add(
            OrderEvent(
                order_id=order.id,
                sequence=int(last_sequence or 0) + 1,
                from_status=from_status.value if from_status else None,
                to_status=to_status.value,
                reason=reason,
            )
        )
        await self.db.flush()

    # ----------------------------------------------------------------- submit
    async def submit(
        self,
        *,
        user_id: uuid.UUID,
        portfolio_id: uuid.UUID,
        request: OrderRequest,
        idempotency_key: str | None = None,
    ) -> tuple[Order, bool]:
        """Submit an order. Returns ``(order, created)``.

        ``created`` is False when ``idempotency_key`` matched an earlier
        submission, in which case that order is returned untouched.
        """
        portfolio = await get_owned_portfolio(
            self.db, user_id, portfolio_id, for_update=True
        )
        if portfolio.account_mode != ACCOUNT_MODE_PAPER:
            raise UnprocessableError("Only paper portfolios can be traded")

        if idempotency_key is not None:
            existing = (
                await self.db.execute(
                    select(Order).where(
                        Order.portfolio_id == portfolio.id,
                        Order.idempotency_key == idempotency_key,
                    )
                )
            ).scalar_one_or_none()
            if existing is not None:
                if not self._same_request(existing, request):
                    raise ConflictError(
                        "Idempotency-Key was already used for a different order"
                    )
                return existing, False

        instrument = await self.db.get(Instrument, request.instrument_id)
        if instrument is None:
            raise NotFoundError("Instrument not found")

        order = Order(
            portfolio_id=portfolio.id,
            instrument_id=instrument.id,
            side=request.side.value,
            order_type=request.order_type.value,
            quantity=request.quantity,
            filled_quantity=Decimal("0"),
            limit_price=request.limit_price,
            status=OrderStatus.PENDING.value,
            idempotency_key=idempotency_key,
        )
        self.db.add(order)
        await self.db.flush()
        await self._record_event(order, None, OrderStatus.PENDING, "Order received")

        problem = self._pre_trade_check(instrument)
        if problem is not None:
            await self._transition(order, OrderStatus.REJECTED, problem)
            return order, True

        try:
            quote = await self.quotes.get_quote(instrument.id)
        except QuoteUnavailableError as exc:
            await self._transition(order, OrderStatus.REJECTED, f"No usable price: {exc}")
            return order, True
        try:
            rate = await self.fx.get_rate(instrument.currency_code, portfolio.base_currency)
        except FxUnavailableError as exc:
            await self._transition(
                order, OrderStatus.REJECTED, f"No usable exchange rate: {exc}"
            )
            return order, True

        await self._execute(order, portfolio, instrument, quote, rate)
        return order, True

    @staticmethod
    def _same_request(order: Order, request: OrderRequest) -> bool:
        return (
            order.instrument_id == request.instrument_id
            and order.side == request.side.value
            and order.order_type == request.order_type.value
            and order.quantity == request.quantity
            and order.limit_price == request.limit_price
        )

    @staticmethod
    def _pre_trade_check(instrument: Instrument) -> str | None:
        if not instrument.is_active:
            return "Instrument is not active"
        return None

    # ---------------------------------------------------------------- execute
    def _fill_price(self, order: Order, quote: Quote) -> Decimal | None:
        """Price the order would fill at now, or None if a limit is not marketable."""
        buying = order.side == OrderSide.BUY.value
        slipped = quantize(
            quote.price * (1 + self.slippage_rate if buying else 1 - self.slippage_rate)
        )
        if order.order_type == OrderType.MARKET.value:
            return slipped
        limit = order.limit_price
        if limit is None:
            raise InvalidOrderTransitionError(f"Limit order {order.id} has no limit price")
        if buying:
            return min(slipped, limit) if quote.price <= limit else None
        return max(slipped, limit) if quote.price >= limit else None

    async def _execute(
        self,
        order: Order,
        portfolio: Portfolio,
        instrument: Instrument,
        quote: Quote,
        rate: FxRate,
    ) -> None:
        price = self._fill_price(order, quote)
        if price is None:
            if order.status == OrderStatus.PENDING.value:
                await self._transition(
                    order,
                    OrderStatus.OPEN,
                    f"Resting: reference price {quote.price} is outside the limit",
                )
            return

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
        cross_currency = instrument.currency_code != portfolio.base_currency
        fill = _Fill.compute(
            position,
            buying=order.side == OrderSide.BUY.value,
            quantity=order.quantity - order.filled_quantity,
            price=price,
            fx_rate=rate.rate,
            cross_currency=cross_currency,
            commission_rate=self.commission_rate,
        )

        problem = await self._funding_problem(portfolio, fill)
        if problem is not None:
            await self._transition(order, OrderStatus.REJECTED, problem)
            return

        trade = Trade(
            order_id=order.id,
            quantity=fill.quantity,
            fill_price=price,
            commission=fill.commission_local,
            slippage=quantize(fill.quantity * abs(price - quote.price)),
            currency_code=instrument.currency_code,
            fx_rate=rate.rate,
            executed_at=datetime.now(UTC),
        )
        self.db.add(trade)
        await self.db.flush()

        await self._book(portfolio, instrument, position, fill, trade)

        order.filled_quantity = order.quantity
        reason = f"Filled {fill.quantity} @ {price} (reference {quote.price} from {quote.source})"
        if cross_currency:
            reason += (
                f"; converted at {_rate_text(rate.rate)} {portfolio.base_currency}/"
                f"{instrument.currency_code} from {rate.source}"
            )
        await self._transition(order, OrderStatus.FILLED, reason)

    async def _funding_problem(self, portfolio: Portfolio, fill: _Fill) -> str | None:
        """Why the account cannot take this fill, or None if it can.

        Cash held as collateral for short positions cannot be spent. A fill that
        only reduces a position (selling a holding, buying to cover) is never
        refused: it lowers the account's risk, and refusing could trap it.
        """
        if not fill.buying and fill.opened and not portfolio.allow_short:
            return (
                f"Insufficient holdings: selling {fill.quantity}, "
                f"{max(fill.before, ZERO)} held "
                "(short selling is not enabled for this portfolio)"
            )
        if not fill.opened:
            return None

        # Collateral for every other short, plus this instrument's after the fill.
        others = await short_collateral(self.db, portfolio.id) - _collateral(
            fill.before, fill.book_before
        )
        reserved_after = others + _collateral(fill.after, fill.book_after)
        if fill.buying:
            required = fill.notional + fill.commission
            available = portfolio.cash_balance - reserved_after
            if required > available:
                held = f" ({reserved_after} is held against short positions)"
                return (
                    f"Insufficient cash: {required} required, "
                    f"{max(available, ZERO)} available{held if reserved_after else ''}"
                )
            return None

        cash_after = portfolio.cash_balance + fill.cash
        if reserved_after > cash_after:
            return (
                f"Insufficient margin: short positions need {reserved_after} of cash "
                f"as collateral, the account would have {cash_after}"
            )
        return None

    async def _book(
        self,
        portfolio: Portfolio,
        instrument: Instrument,
        position: Position | None,
        fill: _Fill,
        trade: Trade,
    ) -> None:
        """Update the position and cash, and post the fill to the ledger."""
        if position is None:
            self.db.add(
                Position(
                    portfolio_id=portfolio.id,
                    instrument_id=instrument.id,
                    quantity=fill.after,
                    average_price=fill.average_after,
                    book_cost=fill.book_after,
                )
            )
        elif fill.after == 0:
            await self.db.delete(position)
        else:
            position.quantity = fill.after
            position.average_price = fill.average_after
            position.book_cost = fill.book_after

        portfolio.cash_balance += fill.cash
        await post_transaction(
            self.db,
            portfolio=portfolio,
            kind=LedgerKind.TRADE_BUY if fill.buying else LedgerKind.TRADE_SELL,
            postings=fill.postings(instrument.id),
            occurred_at=trade.executed_at,
            description=fill.describe(
                instrument.symbol, instrument.currency_code, portfolio.base_currency
            ),
            trade_id=trade.id,
        )

    # ------------------------------------------------------- cancel / process
    async def _get_order(self, portfolio: Portfolio, order_id: uuid.UUID) -> Order:
        order = (
            await self.db.execute(
                select(Order)
                .where(Order.id == order_id, Order.portfolio_id == portfolio.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one_or_none()
        if order is None:
            raise NotFoundError("Order not found")
        return order

    async def cancel(
        self, *, user_id: uuid.UUID, portfolio_id: uuid.UUID, order_id: uuid.UUID
    ) -> Order:
        portfolio = await get_owned_portfolio(
            self.db, user_id, portfolio_id, for_update=True
        )
        order = await self._get_order(portfolio, order_id)
        if OrderStatus(order.status) not in CANCELLABLE:
            raise ConflictError(f"Order is {order.status} and cannot be cancelled")
        await self._transition(order, OrderStatus.CANCELLED, "Cancelled by user")
        return order

    async def process_open_orders(
        self, *, user_id: uuid.UUID, portfolio_id: uuid.UUID
    ) -> list[Order]:
        """Re-price resting limit orders, oldest first. Returns the orders that changed."""
        portfolio = await get_owned_portfolio(
            self.db, user_id, portfolio_id, for_update=True
        )
        open_orders = (
            (
                await self.db.execute(
                    select(Order)
                    .where(
                        Order.portfolio_id == portfolio.id,
                        Order.status == OrderStatus.OPEN.value,
                    )
                    .order_by(Order.created_at, Order.id)
                    .execution_options(populate_existing=True)
                )
            )
            .scalars()
            .all()
        )

        changed: list[Order] = []
        for order in open_orders:
            instrument = await self.db.get(Instrument, order.instrument_id)
            if instrument is None:
                continue
            try:
                quote = await self.quotes.get_quote(instrument.id)
                rate = await self.fx.get_rate(instrument.currency_code, portfolio.base_currency)
            except (QuoteUnavailableError, FxUnavailableError):
                continue  # stays open until a price and exchange rate are available
            await self._execute(order, portfolio, instrument, quote, rate)
            if order.status != OrderStatus.OPEN.value:
                changed.append(order)
        return changed
