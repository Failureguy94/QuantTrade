# Statistical validation

Every performance and risk figure QuantTrade reports is recomputed in
`tests/test_statistical_validation.py` by code it does not share: the
[empyrical](https://github.com/stefan-jansen/empyrical-reloaded) library
(`empyrical-reloaded`, Apache-2.0, a test-only dependency), closed-form results from
SciPy, numerical integration, and published textbook values. Value-at-Risk is also
backtested for coverage. The tests run in CI with the rest of the suite (ADR-026).

A change that makes one of these tests fail changes a number users see. Either the
change is a bug, or the convention has changed on purpose and this document must say
so.

## Test data

Returns are generated with a fixed seed so every run is identical:

| Case | Returns | Periods a year | Annual risk-free rate |
|---|---|---|---|
| daily normal | 756, normal, mean 0.04%, sd 1.2% | 252 | 3% |
| daily fat tails | 504, Student t with 3 degrees of freedom, sd 1% | 252 | 0 |
| daily crash first | 300, starting −12%, −20%, +5% | 252 | 1% |
| weekly | 260, normal, mean 0.2%, sd 2.5% | 52 | 0 |
| monthly | 120, normal, mean 0.8%, sd 4.5% | 12 | 2% |

"Crash first" makes the worst drawdown start at the initial value, which a drawdown
measured only from the first return would miss.

## Backtest performance metrics

Compared with empyrical on the equity curve each case produces from 100,000. Stored
metrics are rounded to 8 decimal places, so the tolerance is 1e-8 absolute (or 1e-9
relative, whichever is larger).

| Metric | empyrical function | Convention (both) |
|---|---|---|
| `total_return` | `cum_returns_final` | compounded simple returns |
| `cagr` | `annual_return` | geometric; see the difference below |
| `annualized_volatility` | `annual_volatility` | sample sd (n − 1) × √periods |
| `sharpe_ratio` | `sharpe_ratio` | mean excess return / sd × √periods, risk-free rate ÷ periods |
| `sortino_ratio` | `sortino_ratio` | mean excess / √mean(min(excess, 0)²), over all periods |
| `max_drawdown` | `max_drawdown` | from the running peak, including the starting value |
| `calmar_ratio` | `calmar_ratio` | CAGR / \|max drawdown\| |

The risk report's `annualized_volatility` and drawdown are checked the same way, to
1e-12 relative (they are not rounded).

**Known differences.**

- **CAGR uses calendar time.** QuantTrade divides by the years between the first and
  last bar (365.25-day years); empyrical counts bars ÷ periods a year. They agree when
  bars are evenly spaced, which is how the comparison is set up. With gaps (a market
  that closes for long holidays, or a series with missing bars) QuantTrade gives the
  growth rate per calendar year and empyrical per trading year; a test pins this down.
  Calmar inherits the difference.
- **Undefined ratios are null.** Where empyrical returns NaN or infinity (Sharpe with
  no volatility, Sortino with no losing period, Calmar with no drawdown), QuantTrade
  reports `null`, because JSON has neither.

Win rate, profit factor, average trade return and exposure are counts and averages
over the engine's own trade list; they are covered by the engine tests, not here.

## Value-at-Risk and expected shortfall

Losses are positive fractions of portfolio value.

| Method | Reference | Tolerance |
|---|---|---|
| Historical, 90 to 99% | empyrical `value_at_risk` and `conditional_value_at_risk` | 1e-12 relative |
| Parametric (normal), 95% and 99%, 1 and 10 periods | SciPy normal quantile; ES by numerical integration of the tail | 1e-9 (VaR), 1e-7 (ES) relative |
| Parametric, standard normal | Published values: VaR 1.6449 / 2.3263, ES 2.0627 / 2.6652 at 95% / 99% (McNeil, Frey and Embrechts; Hull) | 5e-5 absolute (the tables' rounding) |
| Monte Carlo, 200,000 draws | Exact lognormal VaR and ES for the fitted log-return mean and variance | 4 standard errors of the simulated estimate |

Historical VaR is the linear-interpolated empirical quantile (NumPy's default), and
expected shortfall is the mean of the returns at or below it. These are empyrical's
conventions exactly, so the two agree to rounding error.

For Monte Carlo, the exact answer for one asset with log returns X ~ N(μ, σ²) is
VaR = −(exp(μ + σ z) − 1) and ES = 1 − exp(μ + σ²/2) Φ(z − σ) / (1 − c), with
z = Φ⁻¹(1 − c). The tolerance comes from the asymptotic standard error of a sample
quantile, √(p(1 − p)/n) / f(q), and of a tail mean, √(var(tail) / (n p)). A second
test holds two identical assets (a singular covariance matrix) and 30% cash, which
must give 0.7 times the single-asset answer.

## Coverage (Kupiec's test)

A 99% VaR should be exceeded on about 1% of days. Each estimator is refitted daily on
the previous 500 returns and counted over the next 2,000; Kupiec's
proportion-of-failures likelihood ratio must stay below the χ²(1) 99% critical value,
6.63.

| Returns | Method | Exceptions (expected 20) | Kupiec LR | Result |
|---|---|---|---|---|
| normal | historical | 25 | 1.17 | pass |
| normal | parametric | 26 | 1.66 | pass |
| Student t, 3 df | historical | 20 | 0.00 | pass |
| Student t, 3 df | parametric | 38 | 12.95 | **fails** |

The last row is a known limitation, kept as a test: the parametric method assumes
normal returns and understates the 99% loss of fat-tailed ones: here it was exceeded
on 38 days where 20 were expected. Prefer the historical method (or check both) for
instruments with heavy tails.

## Assumptions that are not tested

- Multi-period historical and parametric VaR scale by √horizon (or h × mean and
  √h × sd), which assumes independent, identically distributed returns. Volatility
  clustering makes the 10-day figures optimistic in turbulent periods.
- Monte Carlo fits a multivariate normal to log returns, so it shares the parametric
  method's thin tails.
- The tests check the statistics given a return series. Whether the series is right
  (prices, adjustments, fills) is the job of the engine, market data and trading tests.

## Detecting regressions

Each of these planted bugs made at least one test fail when this suite was added:
expected shortfall divided by the confidence instead of its complement; a "lower"
instead of interpolated quantile; Monte Carlo variance scaled by h² instead of h;
Sortino's downside deviation as a standard deviation; population instead of sample
standard deviation in volatility and in parametric VaR; drawdown ignoring the
starting value.
