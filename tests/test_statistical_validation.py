"""Statistical validation: performance and risk figures against independent references.

Each figure the API reports is recomputed here by something that does not share its
code: the empyrical library (maintained as empyrical-reloaded), closed-form results
derived with SciPy, numerical integration, and published textbook constants. Value-at-
Risk is also backtested for coverage with Kupiec's test. The conventions compared,
the tolerances and the known differences are documented in
docs/statistical-validation.md; a change that breaks a test here changes a reported
number and must update that document.
"""

import math
from datetime import UTC, datetime, timedelta

import empyrical as ep
import numpy as np
import pytest
from scipy import integrate, stats

from app.backtesting.metrics import compute_performance_metrics
from app.risk.metrics import (
    annualized_volatility,
    drawdown_from_returns,
    historical_var,
    monte_carlo_var,
    parametric_var,
)

# Performance metrics are rounded to 8 decimal places before they are stored.
REPORTED = 1e-8
# Figures compared unrounded: only floating-point summation order may differ.
EXACT = 1e-12


def _series(name: str) -> tuple[np.ndarray, int, float]:
    """(simple returns, periods per year, annual risk-free rate) for a named case."""
    rng = np.random.default_rng(20261206)
    if name == "daily normal":
        return rng.normal(0.0004, 0.012, 756), 252, 0.03
    if name == "daily fat tails":
        return 0.01 * rng.standard_t(3, 504) / math.sqrt(3), 252, 0.0
    if name == "daily crash first":
        returns = rng.normal(0.0005, 0.01, 300)
        returns[:3] = [-0.12, -0.2, 0.05]  # the drawdown starts at the initial value
        return returns, 252, 0.01
    if name == "weekly":
        return rng.normal(0.002, 0.025, 260), 52, 0.0
    if name == "monthly":
        return rng.normal(0.008, 0.045, 120), 12, 0.02
    raise ValueError(name)


CASES = ["daily normal", "daily fat tails", "daily crash first", "weekly", "monthly"]


def _metrics(returns: np.ndarray, periods_per_year: int, risk_free: float) -> dict:
    """Metrics of the equity curve those returns produce from 100,000.

    Bars are spaced 365.25 / periods_per_year days apart, so the calendar time the
    API annualises over equals empyrical's count of bars / periods_per_year.
    """
    equity = 100_000 * np.concatenate(([1.0], np.cumprod(1.0 + returns)))
    step = timedelta(days=365.25 / periods_per_year)
    start = datetime(2020, 1, 1, tzinfo=UTC)
    timestamps = [start + i * step for i in range(len(equity))]
    return compute_performance_metrics(
        timestamps, equity.tolist(), periods_per_year=periods_per_year, risk_free_rate=risk_free
    )


# ---------------------------------------------------------------------------
# Backtest performance metrics against empyrical
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("case", CASES)
def test_performance_metrics_match_empyrical(case: str):
    returns, ppy, risk_free = _series(case)
    ours = _metrics(returns, ppy, risk_free)
    rf_per_period = risk_free / ppy

    expected = {
        "total_return": ep.cum_returns_final(returns, starting_value=0),
        "cagr": ep.annual_return(returns, annualization=ppy),
        "annualized_volatility": ep.annual_volatility(returns, annualization=ppy),
        "sharpe_ratio": ep.sharpe_ratio(returns, risk_free=rf_per_period, annualization=ppy),
        "sortino_ratio": ep.sortino_ratio(
            returns, required_return=rf_per_period, annualization=ppy
        ),
        "max_drawdown": ep.max_drawdown(returns),
        "calmar_ratio": ep.calmar_ratio(returns, annualization=ppy),
    }
    for name, reference in expected.items():
        assert ours[name] == pytest.approx(float(reference), abs=REPORTED, rel=1e-9), name


@pytest.mark.parametrize("case", CASES)
def test_risk_report_statistics_match_empyrical(case: str):
    returns, ppy, _ = _series(case)
    assert annualized_volatility(returns, ppy) == pytest.approx(
        ep.annual_volatility(returns, annualization=ppy), rel=EXACT
    )
    assert drawdown_from_returns(returns) == pytest.approx(ep.max_drawdown(returns), rel=EXACT)


def test_undefined_ratios_are_reported_as_missing():
    # empyrical answers NaN or infinity where a ratio is undefined; the API stores
    # JSON, which has neither, so it reports null.
    flat = np.zeros(60)
    ours = _metrics(flat, 252, 0.0)
    assert math.isnan(ep.sharpe_ratio(flat)) and ours["sharpe_ratio"] is None
    assert not math.isfinite(ep.sortino_ratio(flat)) and ours["sortino_ratio"] is None
    assert math.isnan(ep.calmar_ratio(flat)) and ours["calmar_ratio"] is None
    rising = np.full(60, 0.001)
    assert _metrics(rising, 252, 0.0)["sortino_ratio"] is None  # no downside at all
    assert _metrics(rising, 252, 0.0)["max_drawdown"] == ep.max_drawdown(rising) == 0


def test_cagr_annualises_over_calendar_time_not_bar_count():
    # A documented difference: 252 daily returns spread over two calendar years (as
    # a market closed half the time would be) are one year to empyrical, two here.
    returns, _, _ = _series("daily normal")
    returns = returns[:252]
    equity = 100_000 * np.concatenate(([1.0], np.cumprod(1.0 + returns)))
    start = datetime(2020, 1, 1, tzinfo=UTC)
    step = timedelta(days=2 * 365.25 / 252)
    ours = compute_performance_metrics(
        [start + i * step for i in range(len(equity))], equity.tolist(), periods_per_year=252
    )
    growth = float(np.prod(1.0 + returns))
    assert ours["cagr"] == pytest.approx(growth**0.5 - 1, abs=REPORTED)
    assert ep.annual_return(returns, annualization=252) == pytest.approx(growth - 1, rel=EXACT)


# ---------------------------------------------------------------------------
# Value-at-Risk and expected shortfall
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("confidence", [0.9, 0.95, 0.975, 0.99])
def test_historical_var_and_es_match_empyrical(case: str, confidence: float):
    returns, _, _ = _series(case)
    ours = historical_var(returns, confidence)
    cutoff = 1 - confidence
    assert ours.var == pytest.approx(-ep.value_at_risk(returns, cutoff), rel=EXACT)
    assert ours.expected_shortfall == pytest.approx(
        -ep.conditional_value_at_risk(returns, cutoff), rel=EXACT
    )


def test_parametric_var_matches_published_standard_normal_values():
    # Standard normal losses, as tabulated in risk textbooks (McNeil, Frey and
    # Embrechts, Quantitative Risk Management; Hull, Risk Management and Financial
    # Institutions): VaR 95% 1.6449, ES 95% 2.0627; VaR 99% 2.3263, ES 99% 2.6652.
    rng = np.random.default_rng(1)
    sample = rng.normal(size=500)
    standard = (sample - sample.mean()) / sample.std(ddof=1)
    for confidence, var, shortfall in ((0.95, 1.6449, 2.0627), (0.99, 2.3263, 2.6652)):
        estimate = parametric_var(standard, confidence)
        assert estimate.var == pytest.approx(var, abs=5e-5)
        assert estimate.expected_shortfall == pytest.approx(shortfall, abs=5e-5)


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("confidence", [0.95, 0.99])
@pytest.mark.parametrize("horizon", [1, 10])
def test_parametric_var_matches_the_normal_distribution(
    case: str, confidence: float, horizon: int
):
    returns, _, _ = _series(case)
    mean = returns.mean() * horizon
    sigma = returns.std(ddof=1) * math.sqrt(horizon)
    law = stats.norm(loc=mean, scale=sigma)
    var = -law.ppf(1 - confidence)
    # ES as the integral of the loss over the tail, not the closed form the code uses.
    tail, _ = integrate.quad(lambda x: x * law.pdf(x), -np.inf, -var)
    shortfall = -tail / (1 - confidence)

    ours = parametric_var(returns, confidence, horizon)
    assert ours.var == pytest.approx(var, rel=1e-9)
    assert ours.expected_shortfall == pytest.approx(shortfall, rel=1e-7)


def _lognormal_tail(mu: float, sigma: float, confidence: float) -> tuple[float, float]:
    """Exact VaR and ES of a simple return exp(X) - 1 with X ~ N(mu, sigma^2)."""
    z = stats.norm.ppf(1 - confidence)
    var = -math.expm1(mu + sigma * z)
    # E[exp(X); X <= q] = exp(mu + sigma^2 / 2) * Phi(z - sigma)
    partial = math.exp(mu + sigma**2 / 2) * stats.norm.cdf(z - sigma)
    return var, 1 - partial / (1 - confidence)


def _monte_carlo_tolerance(
    mu: float, sigma: float, confidence: float, simulations: int, weight: float = 1.0
) -> tuple[float, float]:
    """Four standard errors of the simulated VaR and ES (asymptotic formulas)."""
    p = 1 - confidence
    z = stats.norm.ppf(p)
    quantile = mu + sigma * z
    # Density of the P&L weight * (exp(X) - 1) at its p-quantile.
    density = stats.norm.pdf(z) / (sigma * weight * math.exp(quantile))
    var_error = math.sqrt(p * (1 - p) / simulations) / density
    draws = weight * np.expm1(stats.norm(mu, sigma).ppf(np.linspace(1e-6, p, 20_001)))
    es_error = math.sqrt(float(np.var(draws)) / (simulations * p))
    return 4 * var_error, 4 * es_error


@pytest.mark.parametrize("case", ["daily normal", "daily fat tails", "weekly"])
@pytest.mark.parametrize("confidence", [0.95, 0.99])
@pytest.mark.parametrize("horizon", [1, 10])
def test_monte_carlo_var_converges_to_the_lognormal_model(
    case: str, confidence: float, horizon: int
):
    returns, _, _ = _series(case)
    logs = np.log1p(returns)
    mu, sigma = logs.mean() * horizon, logs.std(ddof=1) * math.sqrt(horizon)
    simulations = 200_000
    var, shortfall = _lognormal_tail(mu, sigma, confidence)
    var_tolerance, es_tolerance = _monte_carlo_tolerance(mu, sigma, confidence, simulations)

    ours = monte_carlo_var(
        returns, np.array([1.0]), confidence, horizon, simulations=simulations, seed=7
    )
    assert ours.var == pytest.approx(var, abs=var_tolerance)
    assert ours.expected_shortfall == pytest.approx(shortfall, abs=es_tolerance)


def test_monte_carlo_handles_cash_and_perfectly_correlated_assets():
    # Two identical assets (a singular covariance) holding 70% between them, the
    # rest in cash: the P&L is 0.7 x one asset's, so the lognormal answer still holds.
    returns, _, _ = _series("daily normal")
    logs = np.log1p(returns)
    mu, sigma = logs.mean(), logs.std(ddof=1)
    simulations = 200_000
    var, shortfall = _lognormal_tail(mu, sigma, 0.99)
    var_tolerance, es_tolerance = _monte_carlo_tolerance(mu, sigma, 0.99, simulations, 0.7)

    ours = monte_carlo_var(
        np.column_stack([returns, returns]),
        np.array([0.3, 0.4]),
        0.99,
        simulations=simulations,
        seed=11,
    )
    assert ours.var == pytest.approx(0.7 * var, abs=var_tolerance)
    assert ours.expected_shortfall == pytest.approx(0.7 * shortfall, abs=es_tolerance)


# ---------------------------------------------------------------------------
# Coverage: does a 99% VaR fail on about 1% of days?
# ---------------------------------------------------------------------------
def _kupiec_statistic(exceptions: int, days: int, p: float) -> float:
    """Kupiec's proportion-of-failures likelihood ratio, chi-squared(1) if correct."""
    rate = exceptions / days
    if exceptions == 0:
        return -2 * days * math.log(1 - p)

    def log_likelihood(q: float) -> float:
        return (days - exceptions) * math.log(1 - q) + exceptions * math.log(q)

    return -2 * (log_likelihood(p) - log_likelihood(rate))


def _exceptions(returns: np.ndarray, estimator, window: int, confidence: float) -> int:
    count = 0
    for day in range(window, len(returns)):
        estimate = estimator(returns[day - window : day], confidence)
        count += returns[day] < -estimate.var
    return count


CRITICAL_99 = stats.chi2.ppf(0.99, df=1)  # 6.63: reject the model at the 1% level


@pytest.mark.parametrize("estimator", [historical_var, parametric_var])
def test_var_coverage_passes_kupiec_on_normal_returns(estimator):
    rng = np.random.default_rng(42)
    window, days, confidence = 500, 2_000, 0.99
    returns = rng.normal(0.0003, 0.01, window + days)
    exceptions = _exceptions(returns, estimator, window, confidence)
    assert _kupiec_statistic(exceptions, days, 1 - confidence) < CRITICAL_99, exceptions


def test_historical_var_passes_kupiec_on_fat_tails_where_parametric_fails():
    # Documented limitation: the Gaussian model understates a 99% loss when returns
    # have fat tails; historical simulation does not assume a distribution.
    rng = np.random.default_rng(42)
    window, days, confidence = 500, 2_000, 0.99
    returns = 0.01 * rng.standard_t(3, window + days) / math.sqrt(3)

    historical = _exceptions(returns, historical_var, window, confidence)
    parametric = _exceptions(returns, parametric_var, window, confidence)
    assert _kupiec_statistic(historical, days, 1 - confidence) < CRITICAL_99, historical
    assert parametric > days * (1 - confidence)
    assert _kupiec_statistic(parametric, days, 1 - confidence) > CRITICAL_99, parametric
