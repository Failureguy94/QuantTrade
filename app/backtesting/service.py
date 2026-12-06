"""Runs backtests as reproducible experiments (ADR-007)."""

import asyncio
import hashlib
import logging
import uuid
from datetime import UTC, datetime, time
from typing import Any

import numpy as np
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.backtesting.basket import align_bars, run_basket_backtest
from app.backtesting.engine import ENGINE_VERSION, BacktestConfig, BacktestError, run_backtest
from app.backtesting.metrics import PERIODS_PER_YEAR
from app.backtesting.strategies import (
    InvalidStrategyParametersError,
    UnknownStrategyTypeError,
    generate_signals,
    generate_weights,
    get_strategy_definition,
    validate_parameters,
)
from app.core.config import settings
from app.core.errors import NotFoundError, UnprocessableError
from app.core.ratelimit import RateLimitExceeded
from app.market_data.exceptions import MarketDataError
from app.market_data.service import MarketDataService
from app.market_data.types import OHLCVRecord, PriceAdjustmentMode
from app.models.identity import Instrument
from app.models.research import Experiment, SimulationJob, Strategy, StrategyVersion
from app.schemas.experiment import BacktestRequest

logger = logging.getLogger(__name__)

EXPERIMENT_TYPE_BACKTEST = "BACKTEST"
MAX_BACKTEST_BARS = 100_000

STATUS_QUEUED = "QUEUED"
STATUS_RUNNING = "RUNNING"
STATUS_COMPLETED = "COMPLETED"
STATUS_FAILED = "FAILED"


def _simulate(
    bars: list[OHLCVRecord],
    strategy_type: str,
    parameters: dict[str, Any],
    config: BacktestConfig,
) -> dict[str, Any]:
    """CPU-bound part of a backtest; runs in a worker thread."""
    closes = np.array([float(bar.close) for bar in bars], dtype=np.float64)
    signals = generate_signals(strategy_type, parameters, closes)
    return run_backtest(bars, signals, config).to_payload()


def _simulate_basket(
    bars: list[list[OHLCVRecord]],
    symbols: list[str],
    strategy_type: str,
    parameters: dict[str, Any],
    config: BacktestConfig,
) -> dict[str, Any]:
    """CPU-bound part of a basket backtest; runs in a worker thread."""
    closes = np.array(
        [[float(bar.close) for bar in series] for series in bars], dtype=np.float64
    ).T
    weights = generate_weights(strategy_type, parameters, closes)
    return run_basket_backtest(bars, symbols, weights, config).to_payload()


def _instrument_entry(instrument: Instrument) -> dict[str, str]:
    return {
        "id": str(instrument.id),
        "symbol": instrument.symbol,
        "currency": instrument.currency_code,
    }


class BacktestService:
    def __init__(self, db: AsyncSession, market_data: MarketDataService) -> None:
        self.db = db
        self.market_data = market_data

    async def _load_strategy_version(
        self, user_id: uuid.UUID, strategy_version_id: uuid.UUID
    ) -> tuple[Strategy, StrategyVersion]:
        stmt = (
            select(Strategy, StrategyVersion)
            .join(StrategyVersion, StrategyVersion.strategy_id == Strategy.id)
            .where(StrategyVersion.id == strategy_version_id, Strategy.user_id == user_id)
        )
        row = (await self.db.execute(stmt)).one_or_none()
        if row is None:
            raise NotFoundError("Strategy version not found")
        return row[0], row[1]

    async def run_backtest(self, user_id: uuid.UUID, request: BacktestRequest) -> Experiment:
        """Run a backtest now and persist it as an experiment.

        Problems with the request itself raise. Failures while running (no market
        data, provider outage, too few bars) are recorded on the experiment, which
        is returned with status ``FAILED`` so the attempt stays auditable.
        """
        experiment, job = await self.prepare(user_id, request)
        return await self.execute(experiment, job)

    async def enqueue(self, user_id: uuid.UUID, request: BacktestRequest) -> Experiment:
        """Validate and store a backtest for the worker to run (status ``QUEUED``)."""
        waiting = await self.db.scalar(
            select(func.count())
            .select_from(SimulationJob)
            .where(
                SimulationJob.user_id == user_id,
                SimulationJob.status.in_([STATUS_QUEUED, STATUS_RUNNING]),
            )
        )
        if settings.rate_limit_enabled and (waiting or 0) >= settings.max_queued_runs_per_user:
            raise RateLimitExceeded(
                10,
                detail=(
                    f"{waiting} runs are already queued or running "
                    f"(limit {settings.max_queued_runs_per_user}); wait for one to finish"
                ),
            )
        experiment, _ = await self.prepare(user_id, request)
        return experiment

    async def prepare(
        self, user_id: uuid.UUID, request: BacktestRequest
    ) -> tuple[Experiment, SimulationJob]:
        """Check the request and record the experiment and its job as ``QUEUED``."""
        strategy, version = await self._load_strategy_version(
            user_id, request.strategy_version_id
        )
        try:
            parameters = validate_parameters(strategy.strategy_type, version.parameters)
        except (UnknownStrategyTypeError, InvalidStrategyParametersError) as exc:
            raise UnprocessableError(
                f"Strategy version cannot be backtested: {exc}"
            ) from exc

        basket = get_strategy_definition(strategy.strategy_type).universe == "BASKET"
        ids: list[uuid.UUID]
        if basket:
            if request.instrument_ids is None:
                raise UnprocessableError(
                    f"{strategy.strategy_type} trades a basket: give instrument_ids"
                )
            ids = list(request.instrument_ids)
        else:
            if request.instrument_id is None:
                raise UnprocessableError(
                    f"{strategy.strategy_type} trades one instrument: give instrument_id"
                )
            ids = [request.instrument_id]
        instruments = await self._load_instruments(ids)
        currencies = sorted({instrument.currency_code for instrument in instruments})
        if len(currencies) > 1:
            raise UnprocessableError(
                "The instruments in a basket must share one currency; got "
                + ", ".join(currencies)
            )
        subject: dict[str, Any] = (
            {"instruments": [_instrument_entry(instrument) for instrument in instruments]}
            if basket
            else {"instrument": _instrument_entry(instruments[0])}
        )

        adjustment_mode = (
            PriceAdjustmentMode.SPLIT_AND_DIVIDEND if request.adjusted else PriceAdjustmentMode.RAW
        )
        experiment = Experiment(
            user_id=user_id,
            strategy_version_id=version.id,
            experiment_type=EXPERIMENT_TYPE_BACKTEST,
            status=STATUS_QUEUED,
            configuration={
                "request": request.model_dump(mode="json"),
                "strategy": {
                    "id": str(strategy.id),
                    "type": strategy.strategy_type,
                    "version": version.version,
                    "parameters": parameters,
                },
                **subject,
                "execution": {
                    "fill": "next bar open",
                    "adjustment_mode": adjustment_mode.value,
                },
            },
            engine_version=ENGINE_VERSION,
            # Built-in strategies are deterministic: no random numbers are drawn.
            random_seed=None,
        )
        self.db.add(experiment)
        await self.db.flush()
        job = SimulationJob(
            user_id=user_id,
            experiment_id=experiment.id,
            job_type=EXPERIMENT_TYPE_BACKTEST,
            status=STATUS_QUEUED,
            progress=0,
        )
        self.db.add(job)
        await self.db.flush()
        return experiment, job

    async def _load_instruments(self, ids: list[uuid.UUID]) -> list[Instrument]:
        found = {
            instrument.id: instrument
            for instrument in (
                await self.db.execute(select(Instrument).where(Instrument.id.in_(ids)))
            ).scalars()
        }
        missing = [str(instrument_id) for instrument_id in ids if instrument_id not in found]
        if missing:
            if len(ids) == 1:
                raise NotFoundError("Instrument not found")
            raise NotFoundError(f"Instruments not found: {', '.join(missing)}")
        return [found[instrument_id] for instrument_id in ids]

    async def execute(self, experiment: Experiment, job: SimulationJob) -> Experiment:
        """Run a prepared experiment. Everything it needs is in its configuration."""
        configuration = experiment.configuration
        request = BacktestRequest.model_validate(configuration["request"])
        strategy_type: str = configuration["strategy"]["type"]
        parameters: dict[str, Any] = configuration["strategy"]["parameters"]
        adjustment_mode = PriceAdjustmentMode(configuration["execution"]["adjustment_mode"])
        basket = "instruments" in configuration
        subjects: list[dict[str, str]] = (
            configuration["instruments"] if basket else [configuration["instrument"]]
        )
        currency = subjects[0]["currency"]

        experiment.status = job.status = STATUS_RUNNING
        experiment.started_at = datetime.now(UTC)
        await self.db.flush()

        try:
            series: list[list[OHLCVRecord]] = []
            fingerprints: list[str] = []
            data_warnings: list[str] = []
            for position, subject in enumerate(subjects, start=1):
                _, bars, fingerprint, warnings = await self.market_data.get_covering_market_data(
                    uuid.UUID(subject["id"]),
                    interval=request.interval,
                    adjustment_mode=adjustment_mode,
                    start=datetime.combine(request.start, time.min, tzinfo=UTC),
                    end=datetime.combine(request.end, time.max, tzinfo=UTC),
                    provider_name=request.provider,
                    limit=MAX_BACKTEST_BARS,
                )
                series.append(bars)
                fingerprints.append(fingerprint)
                prefix = f"{subject['symbol']}: " if basket else ""
                data_warnings += [prefix + warning for warning in warnings]
                job.progress = 50 * position // len(subjects)
            experiment.data_fingerprint = (
                hashlib.sha256(
                    "\n".join(
                        f"{subject['symbol']}:{fingerprint}"
                        for subject, fingerprint in zip(subjects, fingerprints, strict=True)
                    ).encode()
                ).hexdigest()
                if basket
                else fingerprints[0]
            )

            config = BacktestConfig(
                initial_capital=request.initial_capital,
                commission_bps=request.commission_bps,
                slippage_bps=request.slippage_bps,
                position_size=request.position_size,
                allow_short=request.allow_short,
                fractional_shares=request.fractional_shares,
                periods_per_year=PERIODS_PER_YEAR[request.interval],
                risk_free_rate=request.risk_free_rate,
            )
            if basket:
                aligned, dropped = align_bars(series)
                if len(aligned[0]) < 2:
                    raise BacktestError(
                        f"The instruments have only {len(aligned[0])} bar(s) in common in "
                        "this range; a basket needs bars on the same dates"
                    )
                if dropped:
                    data_warnings.append(
                        f"{dropped} bar(s) on dates when not every instrument traded "
                        "were left out"
                    )
                if request.allow_short:
                    data_warnings.append(
                        "Basket strategies are long-only; allow_short has no effect"
                    )
                symbols = [subject["symbol"] for subject in subjects]
                results = await asyncio.to_thread(
                    _simulate_basket, aligned, symbols, strategy_type, parameters, config
                )
                bars = aligned[0]
            else:
                bars = series[0]
                results = await asyncio.to_thread(
                    _simulate, bars, strategy_type, parameters, config
                )
        except (MarketDataError, BacktestError) as exc:
            logger.info("Backtest %s failed: %s", experiment.id, exc)
            message = exc.message if isinstance(exc, MarketDataError) else str(exc)
            experiment.status = job.status = STATUS_FAILED
            experiment.error_message = job.error_message = message
            experiment.completed_at = datetime.now(UTC)
            await self.db.flush()
            return experiment

        warnings = list(data_warnings)
        if not request.adjusted:
            warnings.append(
                "Unadjusted prices: splits and dividends appear as price jumps and "
                "distort returns."
            )
        results["warnings"] = warnings + results["warnings"]
        results["data"] = {
            "bars": len(bars),
            "first_bar": bars[0].timestamp.isoformat(),
            "last_bar": bars[-1].timestamp.isoformat(),
            "provider": bars[0].provider,
            "currency": currency,
        }
        if basket:
            results["data"]["instruments"] = [
                {"symbol": subject["symbol"], "bars": len(found)}
                for subject, found in zip(subjects, series, strict=True)
            ]

        experiment.results = results
        experiment.status = job.status = STATUS_COMPLETED
        experiment.completed_at = datetime.now(UTC)
        job.progress = 100
        job.result_reference = f"experiments/{experiment.id}"
        await self.db.flush()
        return experiment
