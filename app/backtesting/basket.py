"""Multi-instrument (basket) backtest engine (ADR-024).

Same timing model as the single-instrument engine (no look-ahead):

* the strategy's target weights for bar ``i`` are computed from closes up to and
  including bar ``i``;
* a rebalance to those weights is executed at the **open of bar ``i + 1``**:
  equity is valued at that open, each instrument's target quantity is its weight
  times ``position_size`` times that equity, divided by its open; sells are filled
  first (raising cash), then buys, each moved against the trader by
  ``slippage_bps`` and charged ``commission_bps`` of notional;
* the account is marked to market at each bar's close.

Bars are aligned beforehand so every instrument has a bar at every timestamp.
Basket strategies are long-only. A buy that the remaining cash cannot fund in full
(because costs push the total slightly over) is reduced to what cash allows.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from typing import Any

import numpy as np

from app.backtesting.engine import BacktestConfig, BacktestError
from app.backtesting.metrics import compute_performance_metrics
from app.core.money import ZERO, bps_to_rate, decimal_str, quantize, quantize_down
from app.market_data.types import OHLCVRecord


@dataclass(frozen=True)
class BasketFill:
    timestamp: datetime
    symbol: str
    side: str
    quantity: Decimal
    price: Decimal
    commission: Decimal


@dataclass
class BasketResult:
    symbols: list[str]
    timestamps: list[datetime]
    equity: list[Decimal]
    holdings: list[list[Decimal]]  # per bar, one quantity per instrument
    fills: list[BasketFill]
    rebalances: int
    total_commission: Decimal
    total_slippage: Decimal
    metrics: dict[str, Any]
    warnings: list[str] = field(default_factory=list)

    def to_payload(self) -> dict[str, Any]:
        """JSON-serialisable view. Monetary values are exact decimal strings."""
        return {
            "metrics": self.metrics,
            "final_equity": decimal_str(self.equity[-1]),
            "total_commission": decimal_str(self.total_commission),
            "total_slippage": decimal_str(self.total_slippage),
            "assets": self.symbols,
            "equity_curve": [
                {
                    "timestamp": ts.isoformat(),
                    "equity": decimal_str(eq),
                    "positions": {
                        symbol: decimal_str(quantity)
                        for symbol, quantity in zip(self.symbols, held, strict=True)
                    },
                }
                for ts, eq, held in zip(self.timestamps, self.equity, self.holdings, strict=True)
            ],
            # Rebalancing adds to and trims positions, so fills are reported instead
            # of round trips.
            "trades": [],
            "fills": [
                {
                    "timestamp": fill.timestamp.isoformat(),
                    "symbol": fill.symbol,
                    "side": fill.side,
                    "quantity": decimal_str(fill.quantity),
                    "price": decimal_str(fill.price),
                    "commission": decimal_str(fill.commission),
                }
                for fill in self.fills
            ],
            "warnings": self.warnings,
        }


def _check_inputs(
    bars: Sequence[Sequence[OHLCVRecord]], symbols: Sequence[str], weights: np.ndarray
) -> int:
    if len(bars) < 2 or len(bars) != len(symbols):
        raise BacktestError("A basket needs two or more instruments, each with a symbol")
    count = len(bars[0])
    if count < 2:
        raise BacktestError("At least two bars are required to run a backtest")
    if any(len(series) != count for series in bars):
        raise BacktestError("Every instrument must have a bar at every timestamp")
    for index in range(count):
        stamp = bars[0][index].timestamp
        if any(series[index].timestamp != stamp for series in bars[1:]):
            raise BacktestError("Every instrument must have a bar at every timestamp")
        if index and stamp <= bars[0][index - 1].timestamp:
            raise BacktestError("Bars must be strictly increasing in time")
    if weights.shape != (count, len(bars)):
        raise BacktestError("weights must have one row per bar and one column per instrument")
    finite = weights[np.isfinite(weights).all(axis=1)]
    if np.any(finite < 0) or np.any(finite.sum(axis=1) > 1 + 1e-9):
        raise BacktestError("weights must be non-negative and sum to at most 1")
    return count


def run_basket_backtest(
    bars: Sequence[Sequence[OHLCVRecord]],
    symbols: Sequence[str],
    weights: np.ndarray,
    config: BacktestConfig,
) -> BasketResult:
    """Simulate rebalancing to ``weights`` over aligned ``bars`` (one list per instrument)."""
    weights = np.asarray(weights, dtype=np.float64)
    count = _check_inputs(bars, symbols, weights)
    assets = range(len(bars))
    commission_rate = bps_to_rate(config.commission_bps)
    slippage_rate = bps_to_rate(config.slippage_bps)

    def size(raw: Decimal) -> Decimal:
        if raw <= 0:
            return ZERO
        if config.fractional_shares:
            return quantize_down(raw)
        return raw.quantize(Decimal("1"), rounding=ROUND_DOWN)

    cash = config.initial_capital
    held = [ZERO for _ in assets]
    fills: list[BasketFill] = []
    warnings: list[str] = []
    total_commission = total_slippage = ZERO
    rebalances = bars_in_market = 0
    undersized_warned = False
    timestamps: list[datetime] = []
    equity: list[Decimal] = []
    holdings: list[list[Decimal]] = []

    def fill(asset: int, quantity: Decimal, buying: bool, bar: OHLCVRecord) -> None:
        nonlocal cash, total_commission, total_slippage
        price = quantize(bar.open * (1 + slippage_rate if buying else 1 - slippage_rate))
        notional = quantize(quantity * price)
        commission = quantize(notional * commission_rate)
        cash += -(notional + commission) if buying else notional - commission
        held[asset] += quantity if buying else -quantity
        total_commission += commission
        total_slippage += quantize(quantity * abs(price - bar.open))
        fills.append(
            BasketFill(bar.timestamp, symbols[asset], "BUY" if buying else "SELL",
                       quantity, price, commission)
        )

    for index in range(count):
        row = weights[index - 1] if index else None
        if row is not None and np.isfinite(row).all():
            opens = [bars[asset][index].open for asset in assets]
            value = cash + sum((held[a] * opens[a] for a in assets), ZERO)
            invested = value * config.position_size
            targets = [
                size(invested * Decimal(repr(float(row[a]))) / opens[a]) for a in assets
            ]
            if not undersized_warned and any(
                row[a] > 0 and targets[a] == 0 for a in assets
            ):
                undersized_warned = True
                warnings.append(
                    f"{bars[0][index].timestamp.date()}: an instrument's share of equity "
                    "cannot buy one unit, so it is not held (later occurrences are not "
                    "repeated)"
                )
            traded = False
            for a in assets:  # sells first, to raise the cash for the buys
                if targets[a] < held[a]:
                    fill(a, held[a] - targets[a], False, bars[a][index])
                    traded = True
            for a in assets:
                if targets[a] > held[a]:
                    unit_cost = quantize(opens[a] * (1 + slippage_rate)) * (1 + commission_rate)
                    quantity = min(targets[a] - held[a], size(cash / unit_cost))
                    if quantity > 0:
                        fill(a, quantity, True, bars[a][index])
                        traded = True
            rebalances += traded

        closes = [bars[asset][index].close for asset in assets]
        value = cash + sum((held[a] * closes[a] for a in assets), ZERO)
        if any(held):
            bars_in_market += 1
        timestamps.append(bars[0][index].timestamp)
        equity.append(quantize(value))
        holdings.append(list(held))

    # Benchmark: the basket bought in equal shares on the first bar and never rebalanced.
    first = np.array([float(series[0].close) for series in bars])
    benchmark = [
        float(np.mean(np.array([float(series[i].close) for series in bars]) / first))
        for i in range(count)
    ]
    metrics = compute_performance_metrics(
        timestamps,
        [float(value) for value in equity],
        periods_per_year=config.periods_per_year,
        risk_free_rate=config.risk_free_rate,
        bars_in_market=bars_in_market,
        benchmark_closes=benchmark,
    )
    metrics["open_trades"] = 0
    metrics["rebalances"] = rebalances
    metrics["fills"] = len(fills)

    return BasketResult(
        symbols=list(symbols),
        timestamps=timestamps,
        equity=equity,
        holdings=holdings,
        fills=fills,
        rebalances=rebalances,
        total_commission=total_commission,
        total_slippage=total_slippage,
        metrics=metrics,
        warnings=warnings,
    )


def align_bars(
    series: Sequence[Sequence[OHLCVRecord]],
) -> tuple[list[list[OHLCVRecord]], int]:
    """Keep only the timestamps every instrument has a bar for.

    Returns the aligned bars (one list per instrument, in the same order) and how
    many bars of the longest series were left out.
    """
    common: set[datetime] = set.intersection(*({bar.timestamp for bar in bars} for bars in series))
    aligned = [[bar for bar in bars if bar.timestamp in common] for bars in series]
    longest = max(len(bars) for bars in series)
    return aligned, longest - len(common)
