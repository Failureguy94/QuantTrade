"""Basket (multi-instrument) strategies and backtests (ADR-024)."""

import uuid
from decimal import Decimal

import numpy as np
import pytest
from httpx import AsyncClient
from test_experiments_api import BASE, LAST_BAR, make_strategy_version

from app.backtesting.basket import align_bars, run_basket_backtest
from app.backtesting.engine import BacktestConfig, BacktestError
from app.backtesting.strategies import generate_signals, generate_weights, validate_parameters
from helpers import FakeProvider, make_bars, wave_closes

D = Decimal
NO_COSTS = {"commission_bps": D("0"), "slippage_bps": D("0")}


def config(capital: str = "10000", **overrides) -> BacktestConfig:
    return BacktestConfig(initial_capital=D(capital), **{**NO_COSTS, **overrides})


def basket(*closes: list[float]) -> list[list]:
    """Aligned bars, one list per instrument; each open is the previous close."""
    return [make_bars(series) for series in closes]


def schedule(rows: int, assets: int, at: dict[int, list[float]]) -> np.ndarray:
    weights = np.full((rows, assets), np.nan)
    for row, values in at.items():
        weights[row] = values
    return weights


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------
class TestBasketStrategies:
    def test_defaults_and_kinds(self):
        assert validate_parameters("EQUAL_WEIGHT", {}) == {"rebalance_every": 21}
        with pytest.raises(ValueError, match="use generate_weights"):
            generate_signals("EQUAL_WEIGHT", {}, np.ones(5))
        with pytest.raises(ValueError, match="use generate_signals"):
            generate_weights("SMA_CROSSOVER", {}, np.ones((5, 2)))
        with pytest.raises(ValueError, match="two or more columns"):
            generate_weights("EQUAL_WEIGHT", {}, np.ones((5, 1)))

    def test_equal_weight_rebalances_on_schedule(self):
        weights = generate_weights("EQUAL_WEIGHT", {"rebalance_every": 3}, np.ones((7, 4)))
        rebalancing = [i for i in range(7) if np.isfinite(weights[i]).all()]
        assert rebalancing == [0, 3, 6]
        assert np.allclose(weights[rebalancing], 0.25)

    def test_momentum_rotation_holds_the_strongest_that_rose(self):
        closes = np.array(
            [
                [100.0, 100.0, 100.0],
                [101.0, 99.0, 100.0],
                [110.0, 95.0, 104.0],  # A +10%, B -5%, C +4% over two bars
                [100.0, 90.0, 99.0],  # everything fell over the last two bars
            ]
        )
        params = {"lookback": 2, "top_n": 2, "rebalance_every": 1}
        weights = generate_weights("MOMENTUM_ROTATION", params, closes)
        assert np.isnan(weights[:2]).all()  # not enough history yet
        assert weights[2].tolist() == [0.5, 0.0, 0.5]
        # Nothing rose: all of it stays in cash (each share is 1 / top_n, not 1 / held).
        assert weights[3].tolist() == [0.0, 0.0, 0.0]
        anyway = generate_weights(
            "MOMENTUM_ROTATION", {**params, "require_positive": False}, closes
        )
        assert anyway[3].tolist() == [0.5, 0.0, 0.5]  # A (-0.99%) and C (-1%) fell least

    def test_inverse_volatility_gives_calmer_instruments_more(self):
        # A moves +-2% each bar, B +-1%: A is twice as volatile, so it gets half B's weight.
        swings = np.array([1, -1] * 5, dtype=float)
        a = 100 * np.cumprod(np.r_[1.0, 1 + 0.02 * swings])
        b = 100 * np.cumprod(np.r_[1.0, 1 + 0.01 * swings])
        closes = np.c_[a, b]
        weights = generate_weights(
            "INVERSE_VOLATILITY", {"lookback": 10, "rebalance_every": 100}, closes
        )
        assert np.isnan(weights[:10]).all()
        assert weights[10] == pytest.approx([1 / 3, 2 / 3])

    def test_an_instrument_that_never_moves_is_left_out(self):
        closes = np.c_[np.full(6, 50.0), 100 * np.cumprod(np.r_[1.0, [1.01, 0.99] * 2, 1.01])]
        weights = generate_weights("INVERSE_VOLATILITY", {"lookback": 4}, closes)
        assert weights[4].tolist() == [0.0, 1.0]

    @pytest.mark.parametrize(
        ("strategy_type", "params"),
        [
            ("EQUAL_WEIGHT", {"rebalance_every": 5}),
            ("MOMENTUM_ROTATION", {"lookback": 10, "rebalance_every": 5}),
            ("INVERSE_VOLATILITY", {"lookback": 10, "rebalance_every": 5}),
        ],
    )
    def test_weights_never_use_later_prices(self, strategy_type, params):
        closes = np.c_[wave_closes(80), wave_closes(80, base=60.0), wave_closes(80, drift=-0.1)]
        full = generate_weights(strategy_type, params, closes)
        for cut in (20, 41, 63):
            truncated = generate_weights(strategy_type, params, closes[: cut + 1])
            assert np.array_equal(truncated, full[: cut + 1], equal_nan=True)


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------
class TestBasketEngine:
    def test_buys_at_the_next_open_and_marks_at_the_close(self):
        bars = basket([100.0, 100.0, 110.0], [50.0, 50.0, 40.0])
        result = run_basket_backtest(
            bars, ["A", "B"], schedule(3, 2, {0: [0.5, 0.5]}), config()
        )
        assert result.equity == [D("10000"), D("10000"), D("9500")]  # 50 x 110 + 100 x 40
        assert result.holdings[-1] == [D("50"), D("100")]
        assert [(f.symbol, f.side, f.quantity) for f in result.fills] == [
            ("A", "BUY", D("50")),
            ("B", "BUY", D("100")),
        ]

    def test_rebalancing_sells_the_winner_and_buys_the_laggard(self):
        bars = basket([100.0, 100.0, 200.0, 200.0], [100.0, 100.0, 100.0, 100.0])
        weights = schedule(4, 2, {0: [0.5, 0.5], 2: [0.5, 0.5]})
        result = run_basket_backtest(bars, ["A", "B"], weights, config())
        # At bar 3's open the account is worth 50 x 200 + 50 x 100 = 15000: 7500 each,
        # so A goes to 37 (whole units) and B to 75, leaving 100 in cash.
        assert [(f.symbol, f.side, f.quantity) for f in result.fills[2:]] == [
            ("A", "SELL", D("13")),
            ("B", "BUY", D("25")),
        ]
        assert result.holdings[-1] == [D("37"), D("75")]
        assert result.equity[-1] == D("15000")
        assert result.rebalances == 2

    def test_costs_are_charged_and_buys_stay_within_cash(self):
        bars = basket([100.0, 100.0, 100.0], [100.0, 100.0, 100.0])
        result = run_basket_backtest(
            bars, ["A", "B"], schedule(3, 2, {0: [0.5, 0.5]}), config(commission_bps=D("10"))
        )
        # A: 50 for 5000 + 5 commission. B: the 4995 left buys 49, not 50.
        assert [(f.quantity, f.commission) for f in result.fills] == [
            (D("50"), D("5")),
            (D("49"), D("4.9")),
        ]
        assert result.total_commission == D("9.9")
        assert result.equity[-1] == D("10000") - D("9.9")

    def test_slippage_and_position_size(self):
        bars = basket([100.0, 100.0, 100.0], [20.0, 20.0, 20.0])
        result = run_basket_backtest(
            bars,
            ["A", "B"],
            schedule(3, 2, {0: [0.5, 0.5]}),
            config(slippage_bps=D("100"), position_size=D("0.5"), fractional_shares=True),
        )
        # 2500 each at the open: A at 101 and B at 20.2 after 1% slippage.
        assert [f.price for f in result.fills] == [D("101"), D("20.2")]
        assert result.holdings[-1] == [D("25"), D("125")]  # sized at the open, before slippage
        assert result.total_slippage == D("25") + D("25")

    def test_payload_and_metrics(self):
        bars = basket(wave_closes(60), wave_closes(60, base=80.0))
        weights = generate_weights("EQUAL_WEIGHT", {"rebalance_every": 10}, np.c_[
            [float(bar.close) for bar in bars[0]], [float(bar.close) for bar in bars[1]]
        ])
        payload = run_basket_backtest(bars, ["A", "B"], weights, config()).to_payload()
        assert payload["assets"] == ["A", "B"]
        assert set(payload["equity_curve"][-1]["positions"]) == {"A", "B"}
        assert payload["trades"] == []
        assert payload["fills"][0]["side"] == "BUY"
        metrics = payload["metrics"]
        # Six scheduled rebalances; one that needs no trade is not counted.
        assert metrics["rebalances"] == len({fill["timestamp"] for fill in payload["fills"]})
        assert 1 <= metrics["rebalances"] <= 6
        assert metrics["fills"] == len(payload["fills"])
        assert metrics["closed_trades"] == 0
        # Benchmark: half in each, bought on the first bar and held.
        first, last = bars[0][0].close, bars[0][-1].close
        first_b, last_b = bars[1][0].close, bars[1][-1].close
        expected = float((last / first + last_b / first_b) / 2) - 1
        assert metrics["benchmark_buy_and_hold_return"] == pytest.approx(expected, abs=1e-8)

    def test_inputs_are_checked(self):
        bars = basket([100.0, 101.0, 102.0], [50.0, 51.0, 52.0])
        good = schedule(3, 2, {0: [0.5, 0.5]})
        with pytest.raises(BacktestError, match="two or more instruments"):
            run_basket_backtest(bars[:1], ["A"], good[:, :1], config())
        with pytest.raises(BacktestError, match="at most 1"):
            run_basket_backtest(bars, ["A", "B"], schedule(3, 2, {0: [0.8, 0.5]}), config())
        with pytest.raises(BacktestError, match="non-negative"):
            run_basket_backtest(bars, ["A", "B"], schedule(3, 2, {0: [-0.1, 0.5]}), config())
        shifted = [bars[0], make_bars([50.0, 51.0, 52.0], start=bars[0][1].timestamp.date())]
        with pytest.raises(BacktestError, match="every timestamp"):
            run_basket_backtest(shifted, ["A", "B"], good, config())

    def test_align_bars_keeps_common_dates(self):
        a = make_bars([1.0, 2.0, 3.0, 4.0, 5.0])
        b = [bar for index, bar in enumerate(make_bars([9.0] * 5)) if index != 2]
        aligned, dropped = align_bars([a, b])
        assert [len(series) for series in aligned] == [4, 4]
        assert [bar.close for bar in aligned[0]] == [D(1), D(2), D(4), D(5)]
        assert dropped == 1


# ---------------------------------------------------------------------------
# API
# ---------------------------------------------------------------------------
def basket_payload(version_id: str, instrument_ids, **overrides) -> dict:
    return {
        "strategy_version_id": version_id,
        "instrument_ids": [str(instrument_id) for instrument_id in instrument_ids],
        "start": "2024-01-01",
        "end": LAST_BAR,
        "initial_capital": "100000",
        **overrides,
    }


@pytest.fixture
def us_basket(instruments, fake_provider: FakeProvider):
    fake_provider.history["AAPL"] = make_bars(wave_closes(200))
    fake_provider.history["MSFT"] = make_bars(wave_closes(200, base=300.0, drift=0.2))
    fake_provider.history["SPY"] = make_bars(wave_closes(200, base=450.0, drift=-0.05))
    return [instruments[key] for key in ("XNAS:AAPL", "XNAS:MSFT", "XNYS:SPY")]


async def test_basket_backtest_runs_and_is_recorded(
    async_client: AsyncClient, auth_headers, us_basket
):
    version_id = await make_strategy_version(
        async_client, auth_headers, "MOMENTUM_ROTATION", {"lookback": 20, "rebalance_every": 10}
    )
    response = await async_client.post(
        f"{BASE}/backtests",
        json=basket_payload(version_id, [i.id for i in us_basket]),
        headers=auth_headers,
    )
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "COMPLETED", body["error_message"]
    assert len(body["data_fingerprint"]) == 64

    configuration = body["configuration"]
    assert [i["symbol"] for i in configuration["instruments"]] == ["AAPL", "MSFT", "SPY"]
    assert "instrument" not in configuration
    assert configuration["request"]["instrument_id"] is None

    results = body["results"]
    assert results["assets"] == ["AAPL", "MSFT", "SPY"]
    assert results["data"]["bars"] == 200
    assert results["data"]["instruments"] == [
        {"symbol": symbol, "bars": 200} for symbol in ("AAPL", "MSFT", "SPY")
    ]
    assert len(results["equity_curve"]) == 200
    assert results["metrics"]["rebalances"] >= 1
    assert {fill["symbol"] for fill in results["fills"]} <= {"AAPL", "MSFT", "SPY"}
    assert results["warnings"] == []

    # The same request on the same data is the same result (ADR-007).
    again = await async_client.post(
        f"{BASE}/backtests",
        json=basket_payload(version_id, [i.id for i in us_basket]),
        headers=auth_headers,
    )
    assert again.json()["data_fingerprint"] == body["data_fingerprint"]
    assert again.json()["results"]["equity_curve"] == results["equity_curve"]

    # A basket run can be measured for risk like any other.
    risk = await async_client.post(
        "/api/v1/risk/reports", json={"experiment_id": body["id"]}, headers=auth_headers
    )
    assert risk.status_code == 201, risk.text


async def test_bars_missing_for_one_instrument_are_left_out(
    async_client: AsyncClient, auth_headers, us_basket, fake_provider: FakeProvider
):
    fake_provider.history["MSFT"] = [
        bar for index, bar in enumerate(fake_provider.history["MSFT"]) if index % 50 != 7
    ]
    version_id = await make_strategy_version(async_client, auth_headers, "EQUAL_WEIGHT", {})
    body = (
        await async_client.post(
            f"{BASE}/backtests",
            json=basket_payload(version_id, [i.id for i in us_basket[:2]], allow_short=True),
            headers=auth_headers,
        )
    ).json()
    assert body["status"] == "COMPLETED", body["error_message"]
    assert body["results"]["data"]["bars"] == 196
    warnings = body["results"]["warnings"]
    assert any("4 bar(s) on dates when not every instrument traded" in w for w in warnings)
    assert any("long-only; allow_short has no effect" in w for w in warnings)


async def test_basket_requests_are_checked(
    async_client: AsyncClient, auth_headers, instruments, us_basket
):
    basket_version = await make_strategy_version(async_client, auth_headers, "EQUAL_WEIGHT", {})
    single_version = await make_strategy_version(async_client, auth_headers)
    aapl, msft, _ = us_basket
    ids = [aapl.id, msft.id]

    async def post(body: dict):
        return await async_client.post(f"{BASE}/backtests", json=body, headers=auth_headers)

    for body in (
        basket_payload(basket_version, [aapl.id]),  # one is not a basket
        basket_payload(basket_version, [aapl.id, aapl.id]),
        basket_payload(basket_version, ids, instrument_id=str(aapl.id)),  # both
        {**basket_payload(basket_version, ids), "instrument_ids": None},  # neither
        basket_payload(basket_version, [uuid.uuid4() for _ in range(21)]),
    ):
        assert (await post(body)).status_code == 422, body

    wrong_kind = await post({**basket_payload(basket_version, ids), "instrument_ids": None,
                             "instrument_id": str(aapl.id)})
    assert wrong_kind.status_code == 422
    assert "trades a basket: give instrument_ids" in wrong_kind.json()["detail"]

    single = await post(basket_payload(single_version, ids))
    assert single.status_code == 422
    assert "trades one instrument: give instrument_id" in single.json()["detail"]

    mixed = await post(basket_payload(basket_version, [aapl.id, instruments["XNSE:TCS"].id]))
    assert mixed.status_code == 422
    assert "share one currency; got INR, USD" in mixed.json()["detail"]

    missing = uuid.uuid4()
    unknown = await post(basket_payload(basket_version, [aapl.id, missing]))
    assert unknown.status_code == 404
    assert unknown.json()["detail"] == f"Instruments not found: {missing}"
