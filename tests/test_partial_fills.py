"""Volume-limited partial fills (ADR-023).

A portfolio's fills in one instrument against the same daily bar may add up to
at most 10% (the default ``paper_volume_participation``) of that bar's volume.
AAPL is quoted at 200, so a buy fills at 200.04 with 5 bps commission.
"""

import uuid
from decimal import Decimal

from httpx import AsyncClient
from test_paper_trading_api import BASE, balances, cash, open_portfolio, place

from app.trading.orders import ALLOWED_TRANSITIONS, OrderStatus
from helpers import FakeProvider

D = Decimal


async def detail(client: AsyncClient, headers: dict, portfolio_id: str, order_id: str) -> dict:
    response = await client.get(f"{BASE}/{portfolio_id}/orders/{order_id}", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def process(client: AsyncClient, headers: dict, portfolio_id: str) -> list[dict]:
    response = await client.post(f"{BASE}/{portfolio_id}/orders/process", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def position_quantity(client: AsyncClient, headers: dict, portfolio_id: str) -> Decimal:
    positions = (await client.get(f"{BASE}/{portfolio_id}/positions", headers=headers)).json()
    return D(positions[0]["quantity"]) if positions else D(0)


def test_an_order_can_fill_in_parts():
    assert OrderStatus.PARTIALLY_FILLED in ALLOWED_TRANSITIONS[OrderStatus.PENDING]
    assert OrderStatus.PARTIALLY_FILLED in ALLOWED_TRANSITIONS[OrderStatus.PARTIALLY_FILLED]
    assert OrderStatus.REJECTED not in ALLOWED_TRANSITIONS[OrderStatus.PARTIALLY_FILLED]


async def test_a_large_order_fills_as_volume_trades(
    async_client: AsyncClient, auth_headers, instruments, fake_provider: FakeProvider
):
    aapl = instruments["XNAS:AAPL"]
    fake_provider.set_quote("AAPL", "200", volume=1000, days_ago=1)
    portfolio_id = (await open_portfolio(async_client, auth_headers))["id"]

    order = (await place(async_client, auth_headers, portfolio_id, aapl.id, "BUY", "250")).json()
    assert (order["status"], D(order["filled_quantity"])) == ("PARTIALLY_FILLED", 100)

    # Yesterday's 100 is used up; nothing more fills against the same bar.
    assert await process(async_client, auth_headers, portfolio_id) == []

    # The bar is still forming: 600 more shares trade, so 60 more may fill.
    fake_provider.set_quote("AAPL", "200", volume=1600)
    changed = await process(async_client, auth_headers, portfolio_id)
    assert [(o["status"], D(o["filled_quantity"])) for o in changed] == [
        ("PARTIALLY_FILLED", 160)
    ]

    # A new day's bar brings a new limit, enough for the remaining 90.
    fake_provider.set_quote("AAPL", "200", volume=1000, days_ago=0)
    changed = await process(async_client, auth_headers, portfolio_id)
    assert [(o["status"], D(o["filled_quantity"])) for o in changed] == [("FILLED", 250)]
    assert await process(async_client, auth_headers, portfolio_id) == []

    history = await detail(async_client, auth_headers, portfolio_id, order["id"])
    assert [(e["from_status"], e["to_status"]) for e in history["events"]] == [
        (None, "PENDING"),
        ("PENDING", "PARTIALLY_FILLED"),
        ("PARTIALLY_FILLED", "PARTIALLY_FILLED"),
        ("PARTIALLY_FILLED", "FILLED"),
    ]
    first = history["events"][1]["reason"]
    assert "150 remaining" in first
    assert "10% of the reference bar's volume of 1000 (100 for this portfolio)" in first
    assert [D(t["quantity"]) for t in history["trades"]] == [100, 60, 90]
    bars = [t["quote_as_of"] for t in history["trades"]]
    assert bars[0] == bars[1] != bars[2]

    # Three fills cost the same as one: notional and commission are proportional.
    ledger = await balances(async_client, auth_headers, portfolio_id)
    assert D(ledger["balances"]["SECURITIES"]) == 250 * D("200.04")
    assert D(ledger["balances"]["FEES"]) == D("25.005")
    assert ledger["is_balanced"] and ledger["is_reconciled"]
    assert await cash(async_client, auth_headers, portfolio_id) == D("100000") - D("50035.005")
    assert await position_quantity(async_client, auth_headers, portfolio_id) == 250


async def test_the_limit_covers_all_of_a_portfolios_orders_in_the_instrument(
    async_client: AsyncClient, make_user, instruments, fake_provider: FakeProvider
):
    aapl = instruments["XNAS:AAPL"]
    fake_provider.set_quote("AAPL", "200", volume=1000)
    _, headers = await make_user()
    portfolio_id = (await open_portfolio(async_client, headers))["id"]

    first = (await place(async_client, headers, portfolio_id, aapl.id, "BUY", "80")).json()
    second = (await place(async_client, headers, portfolio_id, aapl.id, "BUY", "50")).json()
    third = (await place(async_client, headers, portfolio_id, aapl.id, "SELL", "10")).json()
    assert first["status"] == "FILLED"
    assert (second["status"], D(second["filled_quantity"])) == ("PARTIALLY_FILLED", 20)
    # Sells count too: the limit is on the portfolio's share of the volume.
    assert (third["status"], D(third["filled_quantity"])) == ("OPEN", 0)
    waiting = await detail(async_client, headers, portfolio_id, third["id"])
    assert waiting["events"][-1]["reason"].startswith("Waiting for volume: fills are limited")

    # Another portfolio has its own limit.
    _, other_headers = await make_user()
    other_id = (await open_portfolio(async_client, other_headers))["id"]
    other = (await place(async_client, other_headers, other_id, aapl.id, "BUY", "100")).json()
    assert other["status"] == "FILLED"

    # Cancelling a partly filled order stops the rest and keeps what filled.
    cancelled = await async_client.post(
        f"{BASE}/{portfolio_id}/orders/{second['id']}/cancel", headers=headers
    )
    assert cancelled.status_code == 200
    assert (cancelled.json()["status"], D(cancelled.json()["filled_quantity"])) == (
        "CANCELLED",
        20,
    )
    assert await position_quantity(async_client, headers, portfolio_id) == 100
    ledger = await balances(async_client, headers, portfolio_id)
    assert ledger["is_balanced"] and ledger["is_reconciled"]


async def test_whole_unit_orders_fill_in_whole_units(
    async_client: AsyncClient, make_user, instruments, fake_provider: FakeProvider
):
    aapl = instruments["XNAS:AAPL"]
    fake_provider.set_quote("AAPL", "200", volume=1005)  # 10% is 100.5
    for quantity, filled in (("150", D("100")), ("150.5", D("100.5"))):
        _, headers = await make_user()
        portfolio_id = (await open_portfolio(async_client, headers))["id"]
        order = (await place(async_client, headers, portfolio_id, aapl.id, "BUY", quantity)).json()
        assert (order["status"], D(order["filled_quantity"])) == ("PARTIALLY_FILLED", filled)


async def test_a_bar_without_volume_does_not_limit_fills(
    async_client: AsyncClient, auth_headers, instruments, fake_provider: FakeProvider
):
    aapl = instruments["XNAS:AAPL"]
    fake_provider.set_quote("AAPL", "200", volume=0)
    portfolio_id = (await open_portfolio(async_client, auth_headers))["id"]
    order = (await place(async_client, auth_headers, portfolio_id, aapl.id, "BUY", "400")).json()
    assert (order["status"], D(order["filled_quantity"])) == ("FILLED", 400)


async def test_the_rest_is_cancelled_when_it_can_no_longer_be_funded(
    async_client: AsyncClient, auth_headers, instruments, fake_provider: FakeProvider
):
    aapl = instruments["XNAS:AAPL"]
    fake_provider.set_quote("AAPL", "200", volume=1000, days_ago=1)
    portfolio_id = (await open_portfolio(async_client, auth_headers))["id"]
    order = (await place(async_client, auth_headers, portfolio_id, aapl.id, "BUY", "300")).json()
    assert D(order["filled_quantity"]) == 100

    withdrawal = await async_client.post(
        f"{BASE}/{portfolio_id}/cash",
        json={"kind": "WITHDRAWAL", "amount": "75000"},
        headers=auth_headers,
    )
    assert withdrawal.status_code == 200, withdrawal.text
    fake_provider.set_quote("AAPL", "200", days_ago=0)  # 100 more could fill, but not be paid for
    changed = await process(async_client, auth_headers, portfolio_id)
    assert [(o["status"], D(o["filled_quantity"])) for o in changed] == [("CANCELLED", 100)]
    assert changed[0]["rejection_reason"].startswith("Remaining 200 cancelled: Insufficient cash")
    assert await position_quantity(async_client, auth_headers, portfolio_id) == 100


async def test_a_partly_filled_limit_order_waits_for_its_price(
    async_client: AsyncClient, auth_headers, instruments, fake_provider: FakeProvider
):
    aapl = instruments["XNAS:AAPL"]
    fake_provider.set_quote("AAPL", "200", volume=1000, days_ago=1)
    portfolio_id = (await open_portfolio(async_client, auth_headers))["id"]
    order = (
        await place(
            async_client, auth_headers, portfolio_id, aapl.id, "BUY", "150", limit_price="210"
        )
    ).json()
    assert (order["status"], D(order["filled_quantity"])) == ("PARTIALLY_FILLED", 100)

    fake_provider.set_quote("AAPL", "215", days_ago=0)  # volume, but above the limit
    assert await process(async_client, auth_headers, portfolio_id) == []

    fake_provider.set_quote("AAPL", "205")
    changed = await process(async_client, auth_headers, portfolio_id)
    assert [(o["status"], D(o["filled_quantity"])) for o in changed] == [("FILLED", 150)]
    trades = (await detail(async_client, auth_headers, portfolio_id, order["id"]))["trades"]
    assert [D(t["fill_price"]) for t in trades] == [D("200.04"), D("205.041")]
    assert uuid.UUID(trades[0]["order_id"]) == uuid.UUID(order["id"])
