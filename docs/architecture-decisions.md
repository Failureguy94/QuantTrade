# Architecture Decisions

## ADR-001: Modular monolith

Keep business domains isolated in one deployable backend initially. Avoid premature
microservices. Extract workers or services only when workload or ownership requires it.

## ADR-002: Multi-market instrument identity

An instrument is identified internally by its UUID and linked to an exchange. Provider
symbols are separate records. Never use a raw Yahoo Finance ticker as the canonical ID.

## ADR-003: Currency and exchange metadata

Every instrument has a trading currency. Every exchange has a timezone, country,
calendar code and default currency. Portfolio base currency is independent of instrument
currency; FX conversion must be explicit and timestamped.

## ADR-004: Financial precision

Use PostgreSQL NUMERIC and Python Decimal for balances, quantities, fees and ledger
entries. Use NumPy floating-point for statistical computation and explicitly convert
validated results at the boundary.

## ADR-005: Provider abstraction

Strategies consume normalized OHLCV data. Provider-specific identifiers, response
formats, rate limits and errors stay inside adapters.

## ADR-006: Research versus execution

Backtesting and paper trading may share accounting and fill-model abstractions, but
paper accounts must be isolated from any future real brokerage integration.

## ADR-007: Reproducibility

Persist strategy version, configuration, data fingerprint, engine version, execution
assumptions and random seed for every experiment.

## ADR-008: Backtests run inside the request

A backtest on daily bars takes milliseconds once the data is cached, so it runs in the
request (CPU work on a worker thread) and the experiment is returned complete. A
`simulation_jobs` row still records each run, so moving long workloads to a queue
later changes where the work happens, not the data model. Run-time failures (no data,
provider outage) are stored on the experiment as `FAILED` rather than raised, so every
attempt is auditable.

## ADR-009: No look-ahead by construction

A strategy returns a target exposure per bar computed only from closes up to that bar.
The engine fills the resulting order at the next bar's open. The rule is enforced by a
test that checks no signal changes when later prices are appended.

## ADR-010: Double-entry ledger behind operational projections

`portfolios.cash_balance` and `positions` are fast-to-read projections. Every change
to them is posted in the same database transaction as one balanced ledger transaction
(debits positive, credits negative, sum zero). The ledger is the accounting record;
the projections are reconciled against it. Work for one portfolio is serialised with a
row lock on the portfolio, which also makes ledger sequence numbers gap-free.

## ADR-011: Paper fills use reference quotes that are never stored

A paper fill prices against the latest daily close from the provider, held briefly in
memory. Quotes are not written to the candle store, so a bar that is still forming
cannot reach backtest data. If the provider is down the newest stored candle is used,
and a price older than the configured limit is refused rather than traded on.

## ADR-012: Rejected orders are records, not errors

An order the paper broker refuses is persisted with status `REJECTED` and a reason,
and the submission still returns `201`. HTTP errors are reserved for requests that are
malformed or refer to something the caller cannot access. Order state changes go
through one transition table and are appended to `order_events`.

## ADR-013: Other users' resources look missing

Every query for a user-owned resource filters on the owner. A resource owned by
someone else returns `404`, identical to a missing one, so identifiers cannot be
probed. Idempotency keys are unique per portfolio for the same reason.

## ADR-014: Market data requires authentication

Every `/market-data` endpoint requires a signed-in user, declared once on the router so
a new endpoint in that module is protected by default. The historical endpoint can
trigger requests to the upstream provider; those must be attributable to an account and
cannot be available to anonymous callers. Authentication is checked before the query
string is validated, so an anonymous request learns nothing from a malformed one. The
plain `/instruments` list reads only local reference data and stays public.

## ADR-015: Deleting an account erases its data

`POST /auth/delete-account` removes the user and everything they own: strategies,
experiments, risk reports, portfolios, orders, trades and the ledger. This is paper
data with no regulatory retention duty, and a person must be able to leave completely.
Trades and ledger transactions are protected from accidental cascades by `RESTRICT`
foreign keys (see the database notes), so the service deletes the rows explicitly,
leaves first, in one transaction. The password is required again, so a stolen access
token alone cannot destroy an account.

## ADR-016: Request limits are counted in process memory

Rate limits, the failed-sign-in lockout and the cap on concurrent runs are counted in
the API process. This needs no extra infrastructure and is correct while the API runs
as one process, the same assumption the quote cache makes (ADR-011). The cost is that
counters reset on restart and are not shared between processes; running several API
processes means moving them to a shared store first. The lockout counts failures per
email address whether or not an account exists, so it cannot be used to discover which
addresses are registered.

## ADR-017: Rotating refresh tokens; the API holds no cookies

Access tokens are short-lived JWTs. Sessions are continued with opaque refresh tokens,
stored only as SHA-256 hashes, that are rotated on every use within a family. A retired
token presented again after a short grace period (which absorbs concurrent requests
from one client) means the token was copied, and the family is revoked. The API takes
and returns tokens in JSON bodies and sets no cookies, so it has no CSRF surface; the
web application keeps the refresh token in an httpOnly cookie on its own origin.
`users.tokens_valid_after` lets a password change or sign-out-everywhere refuse access
tokens that have not expired yet.

## ADR-018: The database is the job queue

Queued backtests are rows in `simulation_jobs`. A worker claims the oldest one with
`SELECT ... FOR UPDATE SKIP LOCKED` and marks it `RUNNING` in the same transaction,
so several workers can run without a queue service and without taking the same job.
The worker runs inside the API process by default and can be run separately
(`python -m app.worker`). A job left `RUNNING` by a dead worker is failed after a
timeout rather than retried, so a job that crashes its worker cannot do so forever;
the user can run it again. The same worker re-prices resting limit orders on an
interval, one portfolio per transaction, under the portfolio row lock that already
serialises order handling (ADR-010).

## ADR-019: A synthetic provider for development and tests

`MARKET_DATA_PROVIDER=synthetic` replaces Yahoo Finance with prices generated from a
seeded random walk per symbol. A given symbol and day always has the same bar, so
demos and browser tests are fast, offline and repeatable, while the data still goes
through the same validation, storage and execution code as real data. Bars are
labelled `SYNTHETIC` in the candle store and in results, and production refuses to
start with this provider, so made-up prices cannot be mistaken for market data. A
request that does not name a provider uses the configured one; naming a provider that
is not configured is an error. One database should not be switched between providers,
because the candle store keeps one bar per instrument, interval and day.

## ADR-020: The database is hosted outside the API's platform

The live demo's API runs on Render and its database on Neon. Render's free Postgres is
deleted 30 days after it is created, so data on it could never outlive a month; Neon's
free plan has no end date. Keeping the database separate also means the API host can
change without moving data. The API reads one `DATABASE_URL` and needs nothing
Neon-specific, with one exception handled in configuration: hosts hand out libpq URLs
such as `?sslmode=require&channel_binding=require`, which SQLAlchemy would pass to
asyncpg as arguments it does not accept, so `sslmode` becomes asyncpg's `ssl` and
`channel_binding` is dropped (asyncpg still encrypts the connection). Use the direct
address, not Neon's `-pooler` one: that pooler runs PgBouncer in transaction mode,
which breaks asyncpg's prepared statements, and the API keeps its own small pool. Neon's
free database pauses when idle, which adds a moment to the first request after a
quiet spell; the free Render API sleeps on the same schedule, so users see one wait.

## ADR-021: Paper short selling with fixed cash collateral

A short is a negative `Position`; `average_price` stays positive and is the price it
was sold at. The sale proceeds are credited to cash, and a `SHORT_POSITIONS` ledger
account (a liability, credit balance) records what is owed at that price, kept apart
from `SECURITIES` so the balances read as a balance sheet and reconciliation checks
longs and shorts separately. One fill can close the existing position and open one on
the other side; it posts a single transaction that releases the closed part's cost,
realises its P&L and carries the opened part at the fill price.

Collateral follows the US Regulation T initial margin: cash of (1 + 0.5) times the
short's value must stay in the account, so opening a short needs half its value in free
cash. Each short is valued at its opening price, not marked to market, so the reserve
only changes when shorts are opened or covered and checking an order needs no prices
for the rest of the portfolio. The cost is realism: there are no maintenance margin
calls or forced buy-ins, borrowing is always available and free, and dividends on
borrowed shares are not charged. Buying to cover is never refused for lack of cash,
even if that leaves cash negative, because refusing would trap the account in its
riskiest position. Short selling is off by default because it changes what a SELL can
do; switching it off later blocks new short sales but never prevents covering.

## ADR-022: One cash currency per portfolio, trades converted at the daily rate

A portfolio keeps its cash in its base currency only. An order for an instrument in
another currency is priced, limited and filled in that currency, then converted into
the base currency at the latest daily close of the currency pair, as a broker that
converts automatically would. The alternative, a cash balance per currency with
explicit conversions, models a real multi-currency account more closely but makes
every cash check, the collateral rule and the ledger multi-dimensional, for little
gain in a paper account. The cost is realism: there is no conversion spread or fee,
and the rate is a daily close, not the rate at the moment of the fill.

Rates come through the market data provider (`fx_symbol` on the provider interface;
Yahoo's `BASEQUOTE=X` bars), trying the inverse pair when the direct one has no data,
so no second data vendor is needed. They are recorded in `fx_rates` and on each
trade, which makes every conversion auditable and gives a fallback when the provider
is down, with the same age limit as quotes.

A position records its `book_cost` in the base currency, at the rates of the trades
that opened it, beside its average price in the instrument's currency. Booking posts
exactly that cost to and from the ledger, so reconciliation is exact rather than
within a tolerance. When a foreign position is reduced, the realised result is split:
the price move valued at today's rate is `REALIZED_PNL`, and the remainder, the
rate's move on the original cost, is `FX_PNL`. Same-currency trades use a rate of 1
and never touch `FX_PNL`. Short collateral is based on book cost, so it is in the base
currency too. Risk reports convert each position's price history with the pair's rate
history, so currency risk is part of the VaR.


## ADR-023: Partial fills limited by a share of the daily bar's volume

A paper order used to fill in full whatever its size, which made a million-share order
in a thinly traded stock as easy as ten shares of Apple. Now a portfolio's fills in one
instrument against the same daily bar may add up to at most
`PAPER_VOLUME_PARTICIPATION` (default 10%) of that bar's volume, a common rule of thumb
for how much of a day's trading one participant can take without moving the price.
What does not fit stays working as `PARTIALLY_FILLED`: the matcher fills more as the
bar's volume grows while it is forming, and again on each new bar. Each fill is its own
trade and ledger transaction, and the order's events record each one.

The limit is per portfolio and instrument rather than per order, so splitting an order
into many small ones does not get around it, and buys and sells share it. Each trade
records `quote_as_of`, the bar its reference price came from, which is how fills against
the same bar are counted. Other portfolios have their own limits: paper accounts do not
compete for liquidity. Orders for whole units fill in whole units. A bar that reports
no volume sets no limit, because no volume usually means the provider does not report
it (or the session has not started), not that nothing can trade.

If the rest of a partly filled order can no longer be paid for, it is cancelled and
what has filled is kept: rejecting it would misstate an order that did trade. Orders
that have not filled at all are rejected as before. The model stays simple on purpose:
there is no order book, the price does not move with the order's size (slippage is
still fixed), and an order waiting for volume holds no cash.
