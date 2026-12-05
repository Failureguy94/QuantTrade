"""Paper order execution.

Scope (ADR-006): only ``PAPER`` portfolios can be traded, and nothing here talks
to a broker. Orders fill in full against a reference quote, moved against the
trader by the configured slippage and charged the configured commission.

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
from app.core.money import bps_to_rate, quantize
from app.models.identity import Instrument
from app.models.portfolio import Order, OrderEvent, Portfolio, Position, Trade
from app.trading.ledger import (
    LedgerAccount,
    LedgerKind,
    Posting,
    post_transaction,
    securities_cost,
)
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


def _collateral(quantity: Decimal, average_price: Decimal) -> Decimal:
    """Cash held against a position: nothing for a long, (1 + margin) x value for a short."""
    if quantity >= 0:
        return Decimal("0")
    return quantize(-quantity * average_price * short_margin_multiplier())


@dataclass(frozen=True)
class _PositionChange:
    """Effect of one fill on a position. Quantities are signed (short < 0) except
    ``closed`` and ``opened``, which split the traded quantity into the part that
    reduces the existing position and the part that grows or opens one."""

    before: Decimal
    average_before: Decimal
    after: Decimal
    average_after: Decimal
    closed: Decimal
    opened: Decimal

    @classmethod
    def of(cls, position: Position | None, delta: Decimal, price: Decimal) -> "_PositionChange":
        before = position.quantity if position is not None else Decimal("0")
        average_before = position.average_price if position is not None else Decimal("0")
        after = before + delta
        if before == 0 or (before > 0) == (delta > 0):
            closed = Decimal("0")
        else:
            closed = min(abs(delta), abs(before))
        opened = abs(delta) - closed

        if after == 0:
            average_after = Decimal("0")
        elif not opened:
            average_after = average_before  # reducing keeps the opening price
        elif closed or before == 0:
            average_after = price  # a new position, possibly on the other side
        else:
            average_after = quantize(
                (abs(before) * average_before + quantize(opened * price)) / abs(after)
            )
        return cls(before, average_before, after, average_after, closed, opened)


def _describe(change: _PositionChange, buying: bool, symbol: str, trade: Trade) -> str:
    at = f"{trade.quantity} {symbol} @ {trade.fill_price}"
    if buying:
        if change.before < 0 and change.opened:
            return f"Buy {at} (covers {change.closed} short, opens {change.opened} long)"
        return f"Buy to cover {at}" if change.closed else f"Buy {at}"
    if change.before > 0 and change.opened:
        return f"Sell {at} (closes {change.closed} long, opens {change.opened} short)"
    return f"Sell short {at}" if change.opened else f"Sell {at}"


class OrderService:
    def __init__(
        self,
        db: AsyncSession,
        quotes: QuoteService,
        *,
        commission_bps: Decimal | None = None,
        slippage_bps: Decimal | None = None,
    ) -> None:
        self.db = db
        self.quotes = quotes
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

        problem = self._pre_trade_check(portfolio, instrument)
        if problem is not None:
            await self._transition(order, OrderStatus.REJECTED, problem)
            return order, True

        try:
            quote = await self.quotes.get_quote(instrument.id)
        except QuoteUnavailableError as exc:
            await self._transition(order, OrderStatus.REJECTED, f"No usable price: {exc}")
            return order, True

        await self._execute(order, portfolio, instrument, quote)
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
    def _pre_trade_check(portfolio: Portfolio, instrument: Instrument) -> str | None:
        if not instrument.is_active:
            return "Instrument is not active"
        if instrument.currency_code != portfolio.base_currency:
            return (
                f"Instrument trades in {instrument.currency_code} but the portfolio is in "
                f"{portfolio.base_currency}; cross-currency orders are not supported"
            )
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
        self, order: Order, portfolio: Portfolio, instrument: Instrument, quote: Quote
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

        buying = order.side == OrderSide.BUY.value
        quantity = order.quantity - order.filled_quantity
        notional = quantize(quantity * price)
        commission = quantize(notional * self.commission_rate)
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
        change = _PositionChange.of(position, quantity if buying else -quantity, price)

        problem = await self._funding_problem(
            portfolio, change, buying=buying, notional=notional, commission=commission
        )
        if problem is not None:
            await self._transition(order, OrderStatus.REJECTED, problem)
            return

        executed_at = datetime.now(UTC)
        trade = Trade(
            order_id=order.id,
            quantity=quantity,
            fill_price=price,
            commission=commission,
            slippage=quantize(quantity * abs(price - quote.price)),
            currency_code=instrument.currency_code,
            executed_at=executed_at,
        )
        self.db.add(trade)
        await self.db.flush()

        await self._book(portfolio, instrument, position, change, trade, notional, buying)

        order.filled_quantity = order.quantity
        await self._transition(
            order,
            OrderStatus.FILLED,
            f"Filled {quantity} @ {price} (reference {quote.price} from {quote.source})",
        )

    async def _funding_problem(
        self,
        portfolio: Portfolio,
        change: "_PositionChange",
        *,
        buying: bool,
        notional: Decimal,
        commission: Decimal,
    ) -> str | None:
        """Why the account cannot take this fill, or None if it can.

        Cash held as collateral for short positions cannot be spent. A fill that
        only reduces a position (selling a holding, buying to cover) is never
        refused: it lowers the account's risk, and refusing could trap it.
        """
        if not buying and change.opened and not portfolio.allow_short:
            return (
                f"Insufficient holdings: selling {change.closed + change.opened}, "
                f"{max(change.before, Decimal('0'))} held "
                "(short selling is not enabled for this portfolio)"
            )
        if not change.opened:
            return None

        # Collateral for every other short, plus this instrument's after the fill.
        others = await short_collateral(self.db, portfolio.id) - _collateral(
            change.before, change.average_before
        )
        reserved_after = others + _collateral(change.after, change.average_after)
        if buying:
            required = notional + commission
            available = portfolio.cash_balance - reserved_after
            if required > available:
                held = f" ({reserved_after} is held against short positions)"
                return (
                    f"Insufficient cash: {required} required, "
                    f"{max(available, Decimal('0'))} available{held if reserved_after else ''}"
                )
            return None

        cash_after = portfolio.cash_balance + notional - commission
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
        change: "_PositionChange",
        trade: Trade,
        notional: Decimal,
        buying: bool,
    ) -> None:
        """Update the position and cash, and post the fill to the ledger.

        A fill can close (part of) the existing position and open a new one on
        the other side, for example selling 15 while 10 are held: 10 are sold
        and 5 sold short. The closed part releases its cost and realises P&L;
        the opened part is carried at its fill price.
        """
        postings: list[Posting] = [Posting(LedgerAccount.FEES, trade.commission)]
        closed_notional = quantize(change.closed * trade.fill_price)
        opened_notional = notional - closed_notional

        if change.closed:
            closing_long = change.before > 0
            account = LedgerAccount.SECURITIES if closing_long else LedgerAccount.SHORT_POSITIONS
            if change.after == 0 or change.opened:
                # The position is closed out: release the ledger's exact
                # remaining balance so the account returns to zero.
                ledger_cost = abs(
                    await securities_cost(self.db, portfolio.id, instrument.id, account)
                )
                cost = ledger_cost or quantize(change.closed * change.average_before)
            else:
                cost = quantize(change.closed * change.average_before)
            if closing_long:
                postings += [
                    Posting(LedgerAccount.SECURITIES, -cost, instrument.id),
                    Posting(LedgerAccount.REALIZED_PNL, cost - closed_notional),
                ]
            else:
                postings += [
                    Posting(LedgerAccount.SHORT_POSITIONS, cost, instrument.id),
                    Posting(LedgerAccount.REALIZED_PNL, closed_notional - cost),
                ]
        if change.opened:
            postings.append(
                Posting(LedgerAccount.SECURITIES, opened_notional, instrument.id)
                if buying
                else Posting(LedgerAccount.SHORT_POSITIONS, -opened_notional, instrument.id)
            )

        if position is None:
            self.db.add(
                Position(
                    portfolio_id=portfolio.id,
                    instrument_id=instrument.id,
                    quantity=change.after,
                    average_price=change.average_after,
                )
            )
        elif change.after == 0:
            await self.db.delete(position)
        else:
            position.quantity = change.after
            position.average_price = change.average_after

        cash = -(notional + trade.commission) if buying else notional - trade.commission
        portfolio.cash_balance += cash
        postings.append(Posting(LedgerAccount.CASH, cash))
        await post_transaction(
            self.db,
            portfolio=portfolio,
            kind=LedgerKind.TRADE_BUY if buying else LedgerKind.TRADE_SELL,
            postings=postings,
            occurred_at=trade.executed_at,
            description=_describe(change, buying, instrument.symbol, trade),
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
            except QuoteUnavailableError:
                continue  # stays open until a price is available
            await self._execute(order, portfolio, instrument, quote)
            if order.status != OrderStatus.OPEN.value:
                changed.append(order)
        return changed
