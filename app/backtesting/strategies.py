"""Built-in strategy catalogue: parameter validation and signal generation.

There are two kinds of strategy (``universe``):

* ``SINGLE`` strategies trade one instrument. They map a series of closing prices
  to a *target exposure* per bar: ``1`` (long), ``0`` (flat) or ``-1`` (short).
* ``BASKET`` strategies trade several instruments at once (ADR-024). They map a
  matrix of closing prices (bars x instruments) to *target weights*: the share of
  equity each instrument should hold after a rebalance. A row of NaN means "do
  not rebalance on this bar"; weights are never negative and sum to at most 1,
  the rest staying in cash.

Either way, the value at index ``i`` may only depend on prices at indices
``<= i``. The engine acts on it at the open of bar ``i + 1``, so no signal can
ever trade on information from its own future (architecture rule 6).
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator


class UnknownStrategyTypeError(ValueError):
    """Requested strategy type is not in the catalogue."""


class InvalidStrategyParametersError(ValueError):
    """Parameters do not satisfy the strategy type's schema."""

    def __init__(self, message: str, errors: list[dict[str, Any]] | None = None) -> None:
        super().__init__(message)
        self.errors = errors or []


class StrategyParams(BaseModel):
    model_config = ConfigDict(extra="forbid")


class BuyAndHoldParams(StrategyParams):
    """No parameters: enter on the first tradable bar and hold."""


class SmaCrossoverParams(StrategyParams):
    fast_window: int = Field(default=20, ge=1, le=1000, description="Fast SMA length in bars")
    slow_window: int = Field(default=50, ge=2, le=2000, description="Slow SMA length in bars")

    @model_validator(mode="after")
    def fast_must_be_shorter(self) -> "SmaCrossoverParams":
        if self.fast_window >= self.slow_window:
            raise ValueError("fast_window must be smaller than slow_window")
        return self


class MomentumParams(StrategyParams):
    lookback: int = Field(default=60, ge=1, le=2000, description="Return lookback in bars")
    threshold: float = Field(
        default=0.0, ge=0.0, le=10.0, description="Minimum absolute lookback return to act on"
    )


class MeanReversionParams(StrategyParams):
    lookback: int = Field(default=20, ge=2, le=2000, description="Rolling window in bars")
    entry_z: float = Field(default=2.0, gt=0.0, le=10.0, description="Z-score to enter at")
    exit_z: float = Field(default=0.5, ge=0.0, le=10.0, description="Z-score to exit at")

    @model_validator(mode="after")
    def exit_inside_entry(self) -> "MeanReversionParams":
        if self.exit_z >= self.entry_z:
            raise ValueError("exit_z must be smaller than entry_z")
        return self


class BasketParams(StrategyParams):
    rebalance_every: int = Field(
        default=21,
        ge=1,
        le=1000,
        description="Bars between rebalances (21 daily bars is about a month)",
    )


class EqualWeightParams(BasketParams):
    """Only the rebalance schedule."""


class MomentumRotationParams(BasketParams):
    lookback: int = Field(default=126, ge=1, le=2000, description="Return lookback in bars")
    top_n: int = Field(
        default=1, ge=1, le=50, description="How many of the strongest instruments to hold"
    )
    require_positive: bool = Field(
        default=True,
        description="Hold an instrument only if its lookback return is positive; "
        "its share stays in cash otherwise",
    )


class InverseVolatilityParams(BasketParams):
    lookback: int = Field(
        default=63, ge=2, le=2000, description="Bars of returns to measure volatility over"
    )


def _buy_and_hold(closes: np.ndarray, params: BuyAndHoldParams) -> np.ndarray:
    return np.ones(len(closes), dtype=np.int8)


def _sma_crossover(closes: np.ndarray, params: SmaCrossoverParams) -> np.ndarray:
    series = pd.Series(closes)
    fast = series.rolling(params.fast_window).mean().to_numpy()
    slow = series.rolling(params.slow_window).mean().to_numpy()
    signal = np.zeros(len(closes), dtype=np.int8)
    ready = ~np.isnan(slow)
    signal[ready & (fast > slow)] = 1
    signal[ready & (fast < slow)] = -1
    return signal


def _momentum(closes: np.ndarray, params: MomentumParams) -> np.ndarray:
    signal = np.zeros(len(closes), dtype=np.int8)
    if len(closes) <= params.lookback:
        return signal
    past = closes[: -params.lookback]
    trailing_return = closes[params.lookback :] / past - 1.0
    tail = signal[params.lookback :]
    tail[trailing_return > params.threshold] = 1
    tail[trailing_return < -params.threshold] = -1
    return signal


def _mean_reversion(closes: np.ndarray, params: MeanReversionParams) -> np.ndarray:
    series = pd.Series(closes)
    mean = series.rolling(params.lookback).mean().to_numpy()
    std = series.rolling(params.lookback).std(ddof=1).to_numpy()
    with np.errstate(divide="ignore", invalid="ignore"):
        zscore = (closes - mean) / std

    signal = np.zeros(len(closes), dtype=np.int8)
    state = 0
    for i, z in enumerate(zscore):
        if np.isfinite(z):
            if state == 0:
                if z <= -params.entry_z:
                    state = 1
                elif z >= params.entry_z:
                    state = -1
            elif state == 1 and z >= -params.exit_z:
                state = 0
            elif state == -1 and z <= params.exit_z:
                state = 0
        # A non-finite z-score (warm-up or a flat window) carries no information,
        # so the previous state is held.
        signal[i] = state
    return signal


def _schedule(bars: int, first: int, every: int) -> np.ndarray:
    """Indices of the rebalance bars: ``first`` (the first bar with enough history)
    and every ``every`` bars after it."""
    if first >= bars:
        return np.array([], dtype=np.int64)
    return np.arange(first, bars, every)


def _no_rebalances(closes: np.ndarray) -> np.ndarray:
    return np.full(closes.shape, np.nan, dtype=np.float64)


def _equal_weight(closes: np.ndarray, params: EqualWeightParams) -> np.ndarray:
    weights = _no_rebalances(closes)
    weights[_schedule(len(closes), 0, params.rebalance_every)] = 1.0 / closes.shape[1]
    return weights


def _momentum_rotation(closes: np.ndarray, params: MomentumRotationParams) -> np.ndarray:
    weights = _no_rebalances(closes)
    held = min(params.top_n, closes.shape[1])
    for i in _schedule(len(closes), params.lookback, params.rebalance_every):
        trailing = closes[i] / closes[i - params.lookback] - 1.0
        # Strongest first; equal returns keep the order the instruments were given in.
        ranked = np.argsort(-trailing, kind="stable")[:held]
        if params.require_positive:
            ranked = ranked[trailing[ranked] > 0]
        row = np.zeros(closes.shape[1])
        row[ranked] = 1.0 / held
        weights[i] = row
    return weights


def _inverse_volatility(closes: np.ndarray, params: InverseVolatilityParams) -> np.ndarray:
    weights = _no_rebalances(closes)
    returns = closes[1:] / closes[:-1] - 1.0  # returns[t] ends at bar t + 1
    for i in _schedule(len(closes), params.lookback, params.rebalance_every):
        window = returns[i - params.lookback : i]
        volatility = np.std(window, axis=0, ddof=1)
        usable = np.isfinite(volatility) & (volatility > 0)
        if not usable.any():
            continue  # nothing measurable: keep the current holdings
        inverse = np.where(usable, 1.0 / np.where(usable, volatility, 1.0), 0.0)
        weights[i] = inverse / inverse.sum()
    return weights


Universe = Literal["SINGLE", "BASKET"]


@dataclass(frozen=True)
class StrategyDefinition:
    strategy_type: str
    name: str
    description: str
    params_model: type[StrategyParams]
    generate: Callable[[np.ndarray, Any], np.ndarray]
    universe: Universe = "SINGLE"

    def parameter_schema(self) -> dict[str, Any]:
        return self.params_model.model_json_schema()

    def default_parameters(self) -> dict[str, Any]:
        return self.params_model().model_dump()


STRATEGY_REGISTRY: dict[str, StrategyDefinition] = {
    definition.strategy_type: definition
    for definition in (
        StrategyDefinition(
            strategy_type="BUY_AND_HOLD",
            name="Buy and hold",
            description="Always long. Useful as a benchmark for the other strategies.",
            params_model=BuyAndHoldParams,
            generate=_buy_and_hold,
        ),
        StrategyDefinition(
            strategy_type="SMA_CROSSOVER",
            name="Moving-average crossover",
            description=(
                "Long while the fast simple moving average is above the slow one; "
                "short (if enabled) while it is below."
            ),
            params_model=SmaCrossoverParams,
            generate=_sma_crossover,
        ),
        StrategyDefinition(
            strategy_type="MOMENTUM",
            name="Time-series momentum",
            description=(
                "Long when the trailing lookback return exceeds the threshold; "
                "short (if enabled) when it is below the negative threshold."
            ),
            params_model=MomentumParams,
            generate=_momentum,
        ),
        StrategyDefinition(
            strategy_type="MEAN_REVERSION",
            name="Z-score mean reversion",
            description=(
                "Buys when price falls entry_z rolling standard deviations below its "
                "rolling mean and exits when it reverts to within exit_z; mirrored for "
                "shorts if enabled."
            ),
            params_model=MeanReversionParams,
            generate=_mean_reversion,
        ),
        StrategyDefinition(
            strategy_type="EQUAL_WEIGHT",
            name="Equal-weight basket",
            description=(
                "Holds every instrument in the basket with the same share of equity, "
                "rebalanced back to equal shares every rebalance_every bars."
            ),
            params_model=EqualWeightParams,
            generate=_equal_weight,
            universe="BASKET",
        ),
        StrategyDefinition(
            strategy_type="MOMENTUM_ROTATION",
            name="Momentum rotation",
            description=(
                "At each rebalance, holds the top_n instruments with the highest "
                "lookback return, in equal shares. With require_positive, an instrument "
                "that has fallen over the lookback is not held and its share stays in cash."
            ),
            params_model=MomentumRotationParams,
            generate=_momentum_rotation,
            universe="BASKET",
        ),
        StrategyDefinition(
            strategy_type="INVERSE_VOLATILITY",
            name="Inverse volatility (naive risk parity)",
            description=(
                "Weights each instrument by the inverse of its volatility over the "
                "lookback, so calmer instruments get larger shares and each contributes "
                "similar risk. Ignores correlations between them."
            ),
            params_model=InverseVolatilityParams,
            generate=_inverse_volatility,
            universe="BASKET",
        ),
    )
}


def get_strategy_definition(strategy_type: str) -> StrategyDefinition:
    definition = STRATEGY_REGISTRY.get(strategy_type.strip().upper())
    if definition is None:
        raise UnknownStrategyTypeError(
            f"Unknown strategy type '{strategy_type}'. "
            f"Supported: {', '.join(sorted(STRATEGY_REGISTRY))}"
        )
    return definition


def validate_parameters(strategy_type: str, parameters: dict[str, Any] | None) -> dict[str, Any]:
    """Validate ``parameters`` for ``strategy_type`` and return them with defaults applied."""
    definition = get_strategy_definition(strategy_type)
    try:
        model = definition.params_model.model_validate(parameters or {})
    except ValidationError as exc:
        errors = [
            {"field": ".".join(str(part) for part in err["loc"]), "message": err["msg"]}
            for err in exc.errors()
        ]
        summary = "; ".join(
            f"{err['field']}: {err['message']}" if err["field"] else err["message"]
            for err in errors
        )
        raise InvalidStrategyParametersError(
            f"Invalid parameters for {definition.strategy_type}: {summary}", errors=errors
        ) from exc
    return model.model_dump()


def generate_signals(
    strategy_type: str, parameters: dict[str, Any] | None, closes: np.ndarray
) -> np.ndarray:
    """Return the target exposure (-1, 0, 1) for every bar of ``closes``."""
    definition = get_strategy_definition(strategy_type)
    if definition.universe != "SINGLE":
        raise ValueError(f"{definition.strategy_type} trades a basket; use generate_weights")
    params = definition.params_model.model_validate(parameters or {})
    prices = np.asarray(closes, dtype=np.float64)
    if prices.ndim != 1:
        raise ValueError("closes must be a one-dimensional price series")
    return definition.generate(prices, params)


def generate_weights(
    strategy_type: str, parameters: dict[str, Any] | None, closes: np.ndarray
) -> np.ndarray:
    """Return target weights (bars x instruments) for a basket strategy, with NaN
    rows on bars that do not rebalance."""
    definition = get_strategy_definition(strategy_type)
    if definition.universe != "BASKET":
        raise ValueError(f"{definition.strategy_type} trades one instrument; use generate_signals")
    params = definition.params_model.model_validate(parameters or {})
    prices = np.asarray(closes, dtype=np.float64)
    if prices.ndim != 2 or prices.shape[1] < 2:
        raise ValueError("closes must be a bars x instruments matrix with two or more columns")
    return definition.generate(prices, params)
