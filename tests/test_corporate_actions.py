"""Dividends and splits on paper positions (ADR-025).

AAPL is quoted at 200, so a buy fills at 200.04 and a sell at 199.96. Trades are
moved into the past after they are placed, so the ex-dates fall after them.
"""

import uuid
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal

import pandas as pd
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from test_paper_trading_api import BASE, balances, cash, open_portfolio, place

from app.market_data.exceptions import ProviderConnectionError
from app.market_data.types import CorporateActionKind
from app.market_data.yahoo import actions_from_history
from app.models.market_data import CorporateAction
from app.models.portfolio import Order, Trade
from app.trading.corporate_actions import _Fill, holding_at
from app.worker import Worker
from helpers import FakeProvider

D = Decimal


def days_ago(days: int) -> datetime:
    return datetime.now(UTC) - timedelta(days=days)


async def backdate(db: AsyncSession, order_id: str, days: int) -> None:
    """Move an order and its fills ``days`` into the past."""
    order, moment = uuid.UUID(order_id), days_ago(days)
    await db.execute(update(Trade).where(Trade.order_id == order).values(executed_at=moment))
    await db.execute(update(Order).where(Order.id == order).values(created_at=moment))
    await db.flush()


async def apply(client: AsyncClient, headers: dict, portfolio_id: str) -> list[dict]:
    response = await client.post(f"{BASE}/{portfolio_id}/corporate-actions/apply", headers=headers)
    assert response.status_code == 200, response.text
    return response.json()


async def position(client: AsyncClient, headers: dict, portfolio_id: str) -> dict | None:
    positions = (await client.get(f"{BASE}/{portfolio_id}/positions", headers=headers)).json()
    return positions[0] if positions else None


@pytest.fixture
async def aapl_account(async_client: AsyncClient, auth_headers, instruments, fake_provider):
    fake_provider.set_quote("AAPL", "200")
    portfolio = await open_portfolio(async_client, auth_headers)
    return portfolio["id"], auth_headers, instruments["XNAS:AAPL"]


# ---------------------------------------------------------------------------
# Provider data and holdings
# ---------------------------------------------------------------------------
def test_yahoo_dividends_are_restated_as_paid():
    # As Yahoo reports AAPL in 2020: dividends divided by the 4-for-1 split of August.
    index = pd.DatetimeIndex(
        ["2020-02-07", "2020-08-07", "2020-08-31", "2020-11-06"], tz="America/New_York"
    )
    frame = pd.DataFrame(
        {"Close": [80.0, 111.1, 129.0, 118.7], "Dividends": [0.1925, 0.205, 0.0, 0.205],
         "Stock Splits": [0.0, 0.0, 4.0, 0.0]},
        index=index,
    )
    actions = [(a.ex_date, a.kind, a.value) for a in actions_from_history(frame)]
    assert actions == [
        (date(2020, 2, 7), CorporateActionKind.DIVIDEND, D("0.77")),
        (date(2020, 8, 7), CorporateActionKind.DIVIDEND, D("0.82")),
        (date(2020, 8, 31), CorporateActionKind.SPLIT, D("4.0")),
        (date(2020, 11, 6), CorporateActionKind.DIVIDEND, D("0.205")),
    ]
    assert actions_from_history(pd.DataFrame()) == []


def test_holdings_on_a_date_follow_trades_and_earlier_splits():
    now = datetime(2026, 6, 30, tzinfo=UTC)
    at = {days: now - timedelta(days=days) for days in (30, 20, 15, 10, 8, 5, 1)}
    fills = [_Fill(at[20], D(10)), _Fill(at[5], D(-4))]
    splits = [(at[10], D(2))]
    assert holding_at(fills, splits, at[30]) == 0
    assert holding_at(fills, splits, at[15]) == 10
    assert holding_at(fills, splits, at[10]) == 10  # the split takes effect from its start
    assert holding_at(fills, splits, at[8]) == 20
    assert holding_at(fills, splits, at[1]) == 16


# ---------------------------------------------------------------------------
# Dividends
# ---------------------------------------------------------------------------
async def test_a_dividend_is_paid_once_on_shares_held_on_the_ex_date(
    async_client: AsyncClient, aapl_account, fake_provider: FakeProvider, db_session: AsyncSession
):
    portfolio_id, headers, aapl = aapl_account
    order = (await place(async_client, headers, portfolio_id, aapl.id, "BUY", "10")).json()
    await backdate(db_session, order["id"], 10)
    before = await cash(async_client, headers, portfolio_id)
    fake_provider.add_action("AAPL", "DIVIDEND", 15, "0.30")  # before the purchase: not due
    fake_provider.add_action("AAPL", "DIVIDEND", 5, "0.25")
    fake_provider.add_action("AAPL", "DIVIDEND", -2, "0.25")  # ex-date still to come

    entries = await apply(async_client, headers, portfolio_id)
    assert [(e["kind"], D(e["value"]), D(e["quantity"]), D(e["amount"])) for e in entries] == [
        ("DIVIDEND", D("0.25"), D(10), D("2.5"))
    ]
    assert entries[0]["symbol"] == "AAPL" and entries[0]["currency_code"] == "USD"
    assert await cash(async_client, headers, portfolio_id) == before + D("2.5")
    ledger = await balances(async_client, headers, portfolio_id)
    assert D(ledger["balances"]["DIVIDENDS"]) == D("-2.5")
    assert ledger["is_balanced"] and ledger["is_reconciled"]
    journal = (await async_client.get(f"{BASE}/{portfolio_id}/ledger", headers=headers)).json()
    assert any(t["description"].startswith("Dividend 0.25 USD x 10 AAPL") for t in journal)

    # Applying again pays nothing more.
    assert len(await apply(async_client, headers, portfolio_id)) == 1
    assert await cash(async_client, headers, portfolio_id) == before + D("2.5")
    listed = (await async_client.get(f"{BASE}/{portfolio_id}/corporate-actions", headers=headers))
    assert [e["id"] for e in listed.json()] == [entries[0]["id"]]


async def test_a_position_sold_after_the_ex_date_still_gets_the_dividend(
    async_client: AsyncClient, aapl_account, fake_provider: FakeProvider, db_session: AsyncSession
):
    portfolio_id, headers, aapl = aapl_account
    bought = (await place(async_client, headers, portfolio_id, aapl.id, "BUY", "10")).json()
    sold = (await place(async_client, headers, portfolio_id, aapl.id, "SELL", "10")).json()
    await backdate(db_session, bought["id"], 10)
    await backdate(db_session, sold["id"], 2)
    fake_provider.add_action("AAPL", "DIVIDEND", 5, "0.25")
    entries = await apply(async_client, headers, portfolio_id)
    assert [D(e["amount"]) for e in entries] == [D("2.5")]
    assert await position(async_client, headers, portfolio_id) is None


async def test_a_short_position_pays_the_dividend(
    async_client: AsyncClient, auth_headers, instruments, fake_provider: FakeProvider,
    db_session: AsyncSession,
):
    aapl = instruments["XNAS:AAPL"]
    fake_provider.set_quote("AAPL", "200")
    response = await async_client.post(
        BASE,
        json={"name": "Short", "base_currency": "USD", "initial_capital": "100000",
              "allow_short": True},
        headers=auth_headers,
    )
    portfolio_id = response.json()["id"]
    order = (await place(async_client, auth_headers, portfolio_id, aapl.id, "SELL", "10")).json()
    await backdate(db_session, order["id"], 10)
    fake_provider.add_action("AAPL", "DIVIDEND", 5, "0.25")
    before = await cash(async_client, auth_headers, portfolio_id)

    entries = await apply(async_client, auth_headers, portfolio_id)
    assert [(D(e["quantity"]), D(e["amount"])) for e in entries] == [(D(-10), D("-2.5"))]
    assert await cash(async_client, auth_headers, portfolio_id) == before - D("2.5")
    journal = (await async_client.get(f"{BASE}/{portfolio_id}/ledger", headers=auth_headers))
    assert any("short, paid to the lender" in t["description"] for t in journal.json())
    ledger = await balances(async_client, auth_headers, portfolio_id)
    assert D(ledger["balances"]["DIVIDENDS"]) == D("2.5")
    assert ledger["is_balanced"] and ledger["is_reconciled"]


async def test_a_foreign_dividend_is_converted(
    async_client: AsyncClient, auth_headers, instruments, fake_provider: FakeProvider,
    db_session: AsyncSession,
):
    reliance = instruments["XNSE:RELIANCE"]
    fake_provider.set_quote("RELIANCE.NS", "2900")
    fake_provider.set_fx("INR", "USD", "0.012")
    portfolio_id = (await open_portfolio(async_client, auth_headers))["id"]
    order = (await place(async_client, auth_headers, portfolio_id, reliance.id, "BUY", "5")).json()
    await backdate(db_session, order["id"], 10)
    fake_provider.add_action("RELIANCE.NS", "DIVIDEND", 5, "10")

    entries = await apply(async_client, auth_headers, portfolio_id)
    # 5 shares x 10 INR = 50 INR, at 0.012 USD per rupee.
    assert [(D(e["amount"]), D(e["fx_rate"]), e["currency_code"]) for e in entries] == [
        (D("0.6"), D("0.012"), "INR")
    ]
    ledger = await balances(async_client, auth_headers, portfolio_id)
    assert ledger["is_balanced"] and ledger["is_reconciled"]


# ---------------------------------------------------------------------------
# Splits
# ---------------------------------------------------------------------------
async def test_a_split_multiplies_shares_and_keeps_the_cost(
    async_client: AsyncClient, aapl_account, fake_provider: FakeProvider, db_session: AsyncSession
):
    portfolio_id, headers, aapl = aapl_account
    bought = (await place(async_client, headers, portfolio_id, aapl.id, "BUY", "10")).json()
    resting = (
        await place(async_client, headers, portfolio_id, aapl.id, "BUY", "5", limit_price="150")
    ).json()
    await backdate(db_session, bought["id"], 10)
    await backdate(db_session, resting["id"], 10)
    # Bought after the split, in post-split shares (fills at the post-split price).
    fake_provider.set_quote("AAPL", "50")
    later = (await place(async_client, headers, portfolio_id, aapl.id, "BUY", "8")).json()
    await backdate(db_session, later["id"], 2)
    fake_provider.add_action("AAPL", "SPLIT", 5, "4")

    entries = await apply(async_client, headers, portfolio_id)
    assert [(e["kind"], D(e["quantity"]), D(e["amount"])) for e in entries] == [
        ("SPLIT", D(10), D(0))
    ]
    held = await position(async_client, headers, portfolio_id)
    assert D(held["quantity"]) == 48  # 10 x 4 + 8
    cost = D("2000.40") + 8 * D("50.01")
    assert D(held["book_cost"]) == cost
    # The same local cost over more shares: (10 x 200.04 + 8 x 50.01) / 48.
    assert D(held["average_price"]) == D("50.01")
    ledger = await balances(async_client, headers, portfolio_id)
    assert D(ledger["balances"]["SECURITIES"]) == cost
    assert ledger["is_balanced"] and ledger["is_reconciled"]

    # The resting order is restated in post-split shares and prices.
    detail = (
        await async_client.get(f"{BASE}/{portfolio_id}/orders/{resting['id']}", headers=headers)
    ).json()
    assert (D(detail["quantity"]), D(detail["limit_price"])) == (D(20), D("37.5"))
    assert detail["events"][-1]["reason"].startswith("Restated for the 4-for-1 split")
    assert detail["status"] == "OPEN"


async def test_a_dividend_after_a_split_counts_post_split_shares(
    async_client: AsyncClient, aapl_account, fake_provider: FakeProvider, db_session: AsyncSession
):
    portfolio_id, headers, aapl = aapl_account
    order = (await place(async_client, headers, portfolio_id, aapl.id, "BUY", "10")).json()
    await backdate(db_session, order["id"], 10)
    fake_provider.add_action("AAPL", "SPLIT", 6, "2")
    fake_provider.add_action("AAPL", "DIVIDEND", 3, "0.1")
    entries = await apply(async_client, headers, portfolio_id)
    by_kind = {e["kind"]: e for e in entries}
    assert D(by_kind["DIVIDEND"]["quantity"]) == 20
    assert D(by_kind["DIVIDEND"]["amount"]) == D("2")
    assert D((await position(async_client, headers, portfolio_id))["quantity"]) == 20


# ---------------------------------------------------------------------------
# Fetching and the worker
# ---------------------------------------------------------------------------
async def test_provider_failures_are_skipped_and_first_reports_kept(
    async_client: AsyncClient, aapl_account, fake_provider: FakeProvider, db_session: AsyncSession
):
    portfolio_id, headers, aapl = aapl_account
    order = (await place(async_client, headers, portfolio_id, aapl.id, "BUY", "10")).json()
    await backdate(db_session, order["id"], 10)

    fake_provider.error = ProviderConnectionError("offline", provider="YAHOO")
    assert await apply(async_client, headers, portfolio_id) == []
    fake_provider.error = None

    fake_provider.add_action("AAPL", "DIVIDEND", 5, "0.77")
    await apply(async_client, headers, portfolio_id)
    # Later restated (as Yahoo does after a split): what was stored stays.
    fake_provider.actions["AAPL"] = []
    fake_provider.add_action("AAPL", "DIVIDEND", 5, "0.1925")
    await apply(async_client, headers, portfolio_id)
    stored = (await db_session.execute(select(CorporateAction.value))).scalars().all()
    assert stored == [D("0.77")]


async def test_the_worker_applies_actions_to_every_portfolio(
    async_client: AsyncClient,
    make_user,
    instruments,
    fake_provider: FakeProvider,
    worker: Worker,
    db_session: AsyncSession,
):
    aapl = instruments["XNAS:AAPL"]
    fake_provider.set_quote("AAPL", "200")
    accounts = []
    for quantity in ("10", "4"):
        _, headers = await make_user()
        portfolio_id = (await open_portfolio(async_client, headers))["id"]
        order = (await place(async_client, headers, portfolio_id, aapl.id, "BUY", quantity)).json()
        await backdate(db_session, order["id"], 10)
        accounts.append((headers, portfolio_id))
    await db_session.flush()
    fake_provider.add_action("AAPL", "DIVIDEND", 5, "0.5")

    assert await worker.apply_corporate_actions() == 2
    assert await worker.apply_corporate_actions() == 0
    paid = []
    for headers, portfolio_id in accounts:
        listed = await async_client.get(f"{BASE}/{portfolio_id}/corporate-actions", headers=headers)
        paid += [D(e["amount"]) for e in listed.json()]
    assert sorted(paid) == [D("2"), D("5")]
    assert await db_session.scalar(select(func.count()).select_from(CorporateAction)) == 1
