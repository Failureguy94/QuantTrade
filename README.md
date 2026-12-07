# QuantTrade

[![CI](https://github.com/Failureguy94/QuantTrade/actions/workflows/ci.yml/badge.svg)](https://github.com/Failureguy94/QuantTrade/actions/workflows/ci.yml)

Quantitative research, backtesting, portfolio risk and paper trading: a FastAPI +
SQLAlchemy 2.0 async + PostgreSQL API, and a Next.js web application (`web/`).

**Live demo:** https://quanttrade-ten.vercel.app (web) on https://quanttrade-api-k8n6.onrender.com
(API docs at `/docs`). It runs on free hosting plans, so the first request after a
quiet spell takes up to a minute while the API wakes. It is a demo: paper trading
only, and do not keep anything there you cannot afford to lose.

| | |
|---|---|
| ![Dashboard](docs/screenshots/dashboard.png) | ![Backtest result](docs/screenshots/backtest.png) |
| ![Paper portfolio](docs/screenshots/portfolio.png) | ![Risk report](docs/screenshots/risk.png) |

## What it does

- **Reference data** for multiple markets: exchanges, instruments and provider symbols.
- **Market data**: a provider interface with a Yahoo Finance adapter, strict OHLCV
  validation, a candle store and a SHA-256 fingerprint of every dataset served.
- **Accounts**: Argon2id password hashing, short-lived JWT access tokens with rotating
  refresh tokens, email verification, password reset, lockout after repeated failed
  sign-ins, and account deletion.
- **Strategies**: a catalogue of built-in strategy types, with user strategies stored as
  immutable parameter versions.
- **Backtesting**: a bar-driven engine with next-open fills, commission and slippage,
  optional shorting, and performance metrics, for one instrument or a basket rebalanced
  on a schedule (equal weight, momentum rotation, inverse volatility). Every run is
  stored as a reproducible experiment.
- **Paper trading**: market and limit orders, an order state machine with event
  history, idempotent submission, partial fills limited by traded volume, positions
  and cash, optional short selling with cash collateral, instruments in other
  currencies converted at the exchange rate, and dividends and splits applied to the
  positions held on the ex-date.
- **Accounting**: a double-entry ledger behind every cash and position change, with a
  reconciliation endpoint.
- **Risk**: historical, parametric and Monte Carlo Value-at-Risk and expected
  shortfall for portfolios and backtests.

Every user-owned resource is scoped to its owner. A resource that belongs to someone
else is reported as `404`, the same as one that does not exist.

### How it fits together

```mermaid
flowchart LR
    browser[Browser]
    subgraph vercel[Vercel]
        web["Next.js web app<br/>pages + /api gateway<br/>session in httpOnly cookies"]
    end
    subgraph render[Render]
        api["FastAPI API<br/>auth, strategies, backtests,<br/>orders, ledger, risk"]
        worker["Worker (in-process)<br/>queued backtests,<br/>limit-order matcher"]
    end
    db[("PostgreSQL on Neon<br/>data, candle store,<br/>job queue")]
    yahoo[Yahoo Finance]

    browser -->|HTTPS| web
    web -->|"server-side, Bearer token"| api
    api --> db
    worker --> db
    api -->|daily bars| yahoo
```

The browser only ever talks to the web app; its server holds the session and forwards
requests to the API. The API is one deployable with the worker inside it, and the
database doubles as the job queue, so there is no other infrastructure. The reasons
are in [docs/architecture-decisions.md](docs/architecture-decisions.md).

### Limits to know about

This is a research and paper-trading system. It does not connect to a broker and must
not be used to handle real money.

- **Cash is held in one currency per portfolio.** Trades in other currencies are
  converted at the latest daily exchange rate, with no spread or conversion fee, and
  there are no foreign-currency cash balances (see ADR-022).
- **Short selling is simplified.** It is off unless a portfolio enables it. Borrowing
  is free and always available, and collateral is fixed when a short is opened: there
  are no margin calls as the price moves (see ADR-021). Backtests can short too,
  without borrow cost or margin.
- **Paper fills are simplified**: orders fill at the latest daily reference price,
  adjusted for a fixed slippage, up to a share of the day's traded volume. There is no
  order book, and a large order does not move the price (see ADR-023).
- **Backtests use daily, weekly or monthly bars.** A basket backtest covers up to 20
  instruments in one currency, only on the dates all of them traded, and is long-only
  (see ADR-024).
- **Dividends and splits come from the provider** and are checked every
  `CORPORATE_ACTIONS_INTERVAL_SECONDS`. A dividend is credited on its ex-date rather
  than its payment date, with no withholding tax, and spin-offs, mergers and rights
  issues are not handled (see ADR-025).
- **Working orders are re-priced periodically**, not continuously: the worker checks
  resting limit orders and the rest of partly filled orders every
  `MATCHER_INTERVAL_SECONDS` against the latest daily reference price.
- **Yahoo Finance is a research feed**, not real-time or exchange-grade, and its
  licensing must be checked before production use. The India calendars cover only
  fixed national holidays (see `app/market_data/calendar.py`).

## Quick start with Docker

```bash
docker compose up --build
```

This starts PostgreSQL, applies the migrations, loads the reference data and serves
the API on http://localhost:8000 (Swagger UI at `/docs`). Settings are read from
`.env` if it exists. The stack uses development credentials and publishes the API on
localhost only.

## Requirements

- Python 3.12+
- Docker, or a local PostgreSQL 16 instance

## Local setup

To run the API from a virtualenv, with only the database in Docker:

```bash
python -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate

pip install -e ".[dev]"
cp .env.example .env             # PowerShell: Copy-Item .env.example .env
docker compose up -d postgres

alembic upgrade head             # create the schema
python -m app.cli seed           # load exchanges and instruments (safe to re-run)
```

Set a real `JWT_SECRET` in `.env` before exposing the API. In production
(`APP_ENV=production`) the application refuses to start with settings that are only
safe locally: the default or a short `JWT_SECRET`, `DEBUG=true`, the development
database URL, or localhost in `CORS_ORIGINS` or `FRONTEND_BASE_URL`.

## Run

```bash
uvicorn app.main:app --reload
```

- Swagger UI: http://localhost:8000/docs
- Health: http://localhost:8000/api/v1/health

## Walkthrough

```bash
API=http://localhost:8000/api/v1

# 1. Register and log in
curl -s -X POST $API/auth/register -H 'Content-Type: application/json' \
  -d '{"email":"trader@quant.example","password":"SecurePassword123!"}'
TOKEN=$(curl -s -X POST $API/auth/login -H 'Content-Type: application/json' \
  -d '{"email":"trader@quant.example","password":"SecurePassword123!"}' \
  | python -c 'import sys,json; print(json.load(sys.stdin)["access_token"])')
AUTH="Authorization: Bearer $TOKEN"

# 2. Find an instrument
AAPL=$(curl -s "$API/market-data/instruments?search=AAPL" -H "$AUTH" \
  | python -c 'import sys,json; print(json.load(sys.stdin)[0]["id"])')

# 3. Create a strategy (this also creates version 1 of its parameters)
VERSION=$(curl -s -X POST $API/strategies -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"name":"SMA 20/50","strategy_type":"SMA_CROSSOVER","parameters":{"fast_window":20,"slow_window":50}}' \
  | python -c 'import sys,json; print(json.load(sys.stdin)["latest_version"]["id"])')

# 4. Backtest it
curl -s -X POST $API/experiments/backtests -H "$AUTH" -H 'Content-Type: application/json' \
  -d "{\"strategy_version_id\":\"$VERSION\",\"instrument_id\":\"$AAPL\",\"start\":\"2022-01-01\",\"end\":\"2024-12-31\"}"

# 5. Open a paper portfolio and buy
PORTFOLIO=$(curl -s -X POST $API/portfolios -H "$AUTH" -H 'Content-Type: application/json' \
  -d '{"name":"Paper","base_currency":"USD","initial_capital":"100000"}' \
  | python -c 'import sys,json; print(json.load(sys.stdin)["id"])')
curl -s -X POST $API/portfolios/$PORTFOLIO/orders -H "$AUTH" \
  -H 'Content-Type: application/json' -H 'Idempotency-Key: my-first-order' \
  -d "{\"instrument_id\":\"$AAPL\",\"side\":\"BUY\",\"quantity\":\"50\"}"

# 6. Value it and measure its risk
curl -s $API/portfolios/$PORTFOLIO/valuation -H "$AUTH"
curl -s -X POST $API/risk/reports -H "$AUTH" -H 'Content-Type: application/json' \
  -d "{\"portfolio_id\":\"$PORTFOLIO\",\"method\":\"HISTORICAL\",\"confidence_level\":0.95}"
```

## API

All paths are under `/api/v1`. Health, registration, login and the plain
`/instruments` list are public; everything else, including every `/market-data`
endpoint, requires `Authorization: Bearer <token>`. Monetary values are exact decimal strings; statistics
are JSON numbers.

Conventions that hold for every endpoint:

- **Errors** are `{"detail": ..., "code": "..."}`. `detail` is for people; `code` is
  stable and meant for programs (`not_found`, `validation_error`, `rate_limited`,
  `invalid_credentials`, `email_not_verified`, ...).
- **Lists** return a JSON array and report the number of matching rows, ignoring
  `limit` and `offset`, in the `X-Total-Count` header.
- **Request ids**: every response has an `X-Request-ID`, which also appears on the
  server's log lines for that request. Send your own to correlate.
- **Limits**: sign-in and registration are limited per client address; backtests,
  risk reports and historical data per user. A refused request is `429` with
  `Retry-After`. Request bodies over 1 MB are `413`.

### Auth, health and reference data

| Method | Path | Purpose |
|---|---|---|
| POST | `/auth/register` | Create a user (email is lower-cased; password ≥ 8 characters) |
| POST | `/auth/login` | Exchange credentials for an access token and a refresh token |
| POST | `/auth/refresh` | Exchange a refresh token for a new pair (single use) |
| POST | `/auth/logout`, `/auth/logout-all` | End one session, or every session |
| GET | `/auth/me` | Current user |
| POST | `/auth/verify-email`, `/auth/resend-verification` | Confirm an email address |
| POST | `/auth/forgot-password`, `/auth/reset-password` | Reset a forgotten password |
| POST | `/auth/change-password` | Change password (ends all other sessions) |
| POST | `/auth/delete-account` | Permanently delete the user and all their data |
| GET | `/health`, `/health/ready` | Liveness; readiness (includes the database) |
| GET | `/instruments` | Active instruments |
| GET | `/market-data/instruments` | Instruments with exchange and provider symbols |
| GET | `/market-data/providers` | Registered providers and their capabilities |
| GET | `/market-data/{instrument_id}/historical` | Validated OHLCV bars with a data fingerprint |

**Sessions.** The access token lasts `ACCESS_TOKEN_MINUTES`. The refresh token lasts
`REFRESH_TOKEN_DAYS` and is single-use: `/auth/refresh` returns a new pair and retires
the token presented. A retired token presented again (after a short grace period for
concurrent requests) is treated as stolen and ends that session. Changing or resetting
the password, and `/auth/logout-all`, invalidate every token issued before, including
access tokens that have not yet expired.

**Email.** Registration sends a verification link, and `/auth/forgot-password` a reset
link, pointing at `FRONTEND_BASE_URL`. With `EMAIL_BACKEND=console` (the default) the
message is written to the log (outside production only, because the link is a
credential); set `EMAIL_BACKEND=smtp` or `brevo` to send it. Sign-in requires a
verified address only when `REQUIRE_EMAIL_VERIFICATION=true`.

### Strategies

| Method | Path | Purpose |
|---|---|---|
| GET | `/strategies/types` | Built-in types with parameter schemas and defaults |
| POST | `/strategies` | Create a strategy and version 1 |
| GET | `/strategies` | List (`include_archived`, `limit`, `offset`) |
| GET, PATCH | `/strategies/{id}` | Read; rename, re-describe or archive |
| POST, GET | `/strategies/{id}/versions` | Append a parameter version; list versions |

Built-in types for one instrument: `BUY_AND_HOLD`, `SMA_CROSSOVER` (`fast_window`,
`slow_window`), `MOMENTUM` (`lookback`, `threshold`), `MEAN_REVERSION` (`lookback`,
`entry_z`, `exit_z`). For a basket, rebalanced every `rebalance_every` bars:
`EQUAL_WEIGHT`, `MOMENTUM_ROTATION` (hold the `top_n` instruments with the highest
`lookback` return; with `require_positive`, not one that fell), and
`INVERSE_VOLATILITY` (weights proportional to 1 / volatility over `lookback`, a
simple form of risk parity that ignores correlations). `/strategies/types` reports
each type's `universe`, `SINGLE` or `BASKET`. Versions are never edited: changing
parameters means adding a version, so an experiment always points at exactly what it
ran.

### Experiments (backtests)

| Method | Path | Purpose |
|---|---|---|
| POST | `/experiments/backtests` | Run a backtest and store it |
| GET | `/experiments` | List with metrics (`status`, `strategy_version_id`) |
| GET, DELETE | `/experiments/{id}` | Full results; delete |
| GET | `/experiments/{id}/jobs` | Job records for the run |

Request fields: `strategy_version_id`, `start`, `end`, then `instrument_id` for a
single-instrument strategy or `instrument_ids` (2 to 20, one currency) for a basket
strategy, and optionally `interval` (`1d`, `1wk`, `1mo`), `adjusted`,
`initial_capital`, `commission_bps`, `slippage_bps`, `position_size`, `allow_short`,
`fractional_shares`, `risk_free_rate`.

The response is `201` whenever the experiment was recorded. Check `status`:
`COMPLETED` carries `results` (metrics, equity curve, trades); `FAILED` carries
`error_message`, for example when the provider has no data for the range.

Add `?async=true` to queue the run instead of waiting for it. The response is then
`202` with `status: QUEUED`; the worker runs it, and `GET /experiments/{id}` reports
`RUNNING`, then `COMPLETED` or `FAILED`. A queued run produces exactly the result an
immediate one would. Each user may have `MAX_QUEUED_RUNS_PER_USER` runs waiting.

If the candle store holds only part of the requested range, the range is fetched
again rather than backtesting on a partial cache. If the provider's own data starts
late or ends early, the run completes and `results.warnings` states what was covered.
Portfolio risk reports apply the same check and carry the same `warnings`.

How a backtest trades: the signal for a bar uses closes up to and including that bar,
and the order fills at the **next bar's open**, so a strategy cannot act on information
it would not have had. A basket rebalances the same way: target weights come from
closes up to the rebalance bar, and at the next open each instrument is bought or sold
to its weight times `position_size` of the equity at that open, sells before buys. Its
bars are aligned to the dates every instrument traded (a warning says how many were
left out), its results list `fills` and per-instrument `positions` on the equity
curve instead of round trips, and its benchmark is the basket bought in equal shares
on the first bar and held. The stored experiment records the strategy version and
parameters, the full request, the engine version and the fingerprint of the bars used.
Re-running the same request on the same data gives the same result.

### Portfolios and paper trading

| Method | Path | Purpose |
|---|---|---|
| POST, GET | `/portfolios` | Open a paper portfolio; list |
| GET, PATCH | `/portfolios/{id}` | Read; rename |
| POST | `/portfolios/{id}/cash` | Deposit or withdraw |
| GET | `/portfolios/{id}/positions` | Holdings |
| GET | `/portfolios/{id}/valuation` | Mark to market at the latest reference prices |
| POST, GET | `/portfolios/{id}/snapshots` | Record / list equity history |
| POST, GET | `/portfolios/{id}/orders` | Submit an order; list (`status`) |
| POST | `/portfolios/{id}/orders/process` | Work resting and partly filled orders now |
| GET | `/portfolios/{id}/orders/{order_id}` | Order with its event history and fills |
| POST | `/portfolios/{id}/orders/{order_id}/cancel` | Cancel a resting or partly filled order |
| GET | `/portfolios/{id}/trades` | Fills |
| GET | `/portfolios/{id}/ledger` | Double-entry journal |
| GET | `/portfolios/{id}/ledger/balances` | Account balances and reconciliation |
| GET | `/portfolios/{id}/corporate-actions` | Dividends and splits applied to the portfolio |
| POST | `/portfolios/{id}/corporate-actions/apply` | Fetch and apply dividends and splits now |
| GET, PUT | `/portfolios/{id}/allocations` | Strategy weights (recorded intent; places no orders) |

**Orders.** `side` is `BUY` or `SELL`; `order_type` is `MARKET` (default) or `LIMIT`
with a `limit_price`. Submitting returns `201` with the order. An order the paper
broker refuses — not enough cash, nothing to sell, not enough margin, no usable price
or exchange rate — is still created, with `status: REJECTED` and a `rejection_reason`, so always read
`status`. A limit order that is not yet marketable, or an order waiting for volume, is
`OPEN` until it is filled by the worker (or by calling `/orders/process` yourself) or
cancelled.

**Idempotency.** Send an `Idempotency-Key` header to make a submission safe to retry.
Repeating the same request with the same key returns the original order with `200`;
reusing a key for a different order returns `409`. Keys are scoped to the portfolio.

**Fill model.** The reference price is the close of the most recent daily bar from
the provider (cached for `QUOTE_CACHE_TTL_SECONDS`). If the provider is unreachable,
the newest stored daily candle is used instead, and if the newest price is older than
`QUOTE_MAX_AGE_DAYS` the order is rejected. Buys fill at the reference price plus
`PAPER_SLIPPAGE_BPS`, sells at the reference minus it, never beyond a limit price;
`PAPER_COMMISSION_BPS` of notional is charged.

**Partial fills.** A portfolio's fills in one instrument against the same daily bar
may add up to `PAPER_VOLUME_PARTICIPATION` (default 0.1, i.e. 10%) of the bar's volume,
in whole units for an order of whole units. A larger order fills that much and becomes
`PARTIALLY_FILLED` (`filled_quantity` says how much); the rest keeps working and fills
as more volume trades, both while today's bar is forming and on later days. An order
that cannot fill at all yet is `OPEN`. Each fill is a separate trade, with `quote_as_of`
naming its bar. Cancelling a partly filled order keeps what has filled; if the rest can
no longer be paid for, it is cancelled with a `rejection_reason`. A bar that reports no
volume sets no limit.

**Other currencies.** A portfolio can trade an instrument priced in any currency.
The order, its limit price, the fill price and commission are in the instrument's
currency; the fill is converted into the portfolio's currency at the close of the
latest daily bar of the currency pair (Yahoo `INRUSD=X`, or the inverse pair
inverted), which is recorded on the trade as `fx_rate`. Rates are cached like quotes
and kept in `fx_rates`; if the provider cannot be reached the newest stored rate is
used, and a rate older than `QUOTE_MAX_AGE_DAYS` is refused. Positions keep their
average price in the instrument's currency and their `book_cost` in the portfolio's,
and the valuation converts market value at today's rate, so unrealised P&L includes
the currency's move.

**Short selling.** Create the portfolio with `"allow_short": true`, or switch it with
`PATCH /portfolios/{id}`. A `SELL` for more than is held then sells the rest short: the
position's `quantity` goes negative and the proceeds are credited to cash. Cash worth
(1 + `PAPER_SHORT_MARGIN_RATE`, default 0.5) times each short's opening value is held
as collateral: a short sale is refused if cash would fall below it, and purchases and
withdrawals cannot spend it. The valuation reports it as `cash_reserved`. A `BUY`
covers the short, and buying back is never refused for lack of cash. One order can
close a position and open one on the other side (selling 15 while 10 are held leaves
5 short). Turning `allow_short` off blocks new short sales only.

**Ledger.** Each deposit, withdrawal and fill posts one balanced transaction (debits
positive, credits negative, summing to zero) across `CASH`, `SECURITIES` (long
holdings at cost), `SHORT_POSITIONS` (shares owed, at the price they were sold short),
`CONTRIBUTED_CAPITAL`, `REALIZED_PNL`, `FX_PNL`, `DIVIDENDS` and `FEES`, all in the
portfolio's currency. When a position in another currency is reduced, the realised result is split:
the price move, valued at today's rate, goes to `REALIZED_PNL` and the rest, the
exchange rate's move on the position's cost, to `FX_PNL`. `/ledger/balances` compares
the ledger with the portfolio's cash and positions' book cost, longs and shorts
separately, and reports `is_reconciled`; they must agree to the last decimal.

### Risk

| Method | Path | Purpose |
|---|---|---|
| POST | `/risk/reports` | Compute and store a report for a portfolio or an experiment |
| GET | `/risk/reports` | List (`portfolio_id`, `experiment_id`) |
| GET | `/risk/reports/{id}` | Read |

Give exactly one of `portfolio_id` or `experiment_id`, plus optionally `method`
(`HISTORICAL`, `PARAMETRIC`, `MONTE_CARLO`), `confidence_level`, `horizon_days`,
`lookback_days`, `simulations` and `random_seed`.

Value-at-Risk and expected shortfall are reported as positive fractions of portfolio
value and as currency amounts. A portfolio report measures the *current* holdings
over the last `lookback_days` sessions, in the portfolio's currency: prices of
positions in other currencies are converted day by day with the pair's rate history,
so the currency's moves count as risk (if no history is available the latest rate is
used and the report warns that currency risk is left out); an experiment report uses the returns of the
backtest's equity curve. Horizons longer than one period use square-root-of-time
scaling for the historical and parametric methods and are simulated directly by Monte
Carlo. The Monte Carlo seed is stored with the report (generated if you do not supply
one), so a report can be reproduced.

## Configuration

Set in `.env` (see `.env.example`):

| Variable | Default | Purpose |
|---|---|---|
| `DATABASE_URL` | local Postgres on 5433 | Async SQLAlchemy URL |
| `JWT_SECRET` | development placeholder | Token signing key (≥ 32 characters in production) |
| `JWT_ALGORITHM` | `HS256` | Signing algorithm |
| `ACCESS_TOKEN_MINUTES` | `30` | Access token lifetime |
| `REFRESH_TOKEN_DAYS` | `30` | Refresh token (session) lifetime |
| `CORS_ORIGINS` | `http://localhost:3000` | Allowed browser origins (comma-separated or a JSON list) |
| `FRONTEND_BASE_URL` | `http://localhost:3000` | Where emailed links point |
| `REQUIRE_EMAIL_VERIFICATION` | `false` | Refuse sign-in until the email is confirmed |
| `EMAIL_BACKEND` | `console` | `console` (log), `smtp`, or `brevo` (HTTPS API, for hosts that block SMTP ports) |
| `EMAIL_FROM`, `SMTP_HOST`, `SMTP_PORT`, `SMTP_USERNAME`, `SMTP_PASSWORD`, `SMTP_STARTTLS` | | SMTP delivery |
| `BREVO_API_KEY` | | Brevo delivery; `EMAIL_FROM` must be a sender verified in Brevo |
| `RATE_LIMIT_ENABLED` | `true` | Master switch for the limits below |
| `RATE_LIMIT_AUTH_PER_MINUTE` | `20` | Account routes, per client address |
| `RATE_LIMIT_BACKTESTS_PER_MINUTE` | `12` | Backtests, per user |
| `RATE_LIMIT_RISK_PER_MINUTE` | `30` | Risk reports, per user |
| `RATE_LIMIT_MARKET_DATA_PER_MINUTE` | `60` | Historical data requests, per user |
| `LOGIN_MAX_FAILURES`, `LOGIN_LOCKOUT_MINUTES` | `5`, `15` | Failed sign-ins per email before a lockout |
| `MAX_CONCURRENT_RUNS_PER_USER` | `2` | Backtests and risk reports in flight per user |
| `MAX_REQUEST_BODY_BYTES` | `1048576` | Largest accepted request body |
| `WORKER_EMBEDDED` | `true` | Run the worker inside the API process |
| `WORKER_POLL_SECONDS` | `2` | How often an idle worker looks for queued runs |
| `MATCHER_INTERVAL_SECONDS` | `60` | How often resting and partly filled orders are re-priced |
| `JOB_TIMEOUT_MINUTES` | `30` | When a run with no progress counts as abandoned |
| `MAX_QUEUED_RUNS_PER_USER` | `5` | Queued or running async backtests per user |
| `LOG_FORMAT`, `LOG_LEVEL` | by environment, `INFO` | `text` or `json` (default in production) |
| `SENTRY_DSN` | | Error reporting (needs `pip install '.[sentry]'`) |
| `MARKET_DATA_PROVIDER` | `yahoo` | `yahoo`, or `synthetic` for made-up but repeatable prices (development and tests; refused in production) |
| `PAPER_COMMISSION_BPS` | `5` | Paper commission, basis points of notional |
| `PAPER_SLIPPAGE_BPS` | `2` | Paper slippage, basis points of price |
| `PAPER_SHORT_MARGIN_RATE` | `0.5` | Collateral held on top of a short's proceeds, as a fraction of its opening value |
| `PAPER_VOLUME_PARTICIPATION` | `0.1` | Largest share of a daily bar's volume a portfolio's fills in one instrument may take (above 0, at most 1) |
| `CORPORATE_ACTIONS_INTERVAL_SECONDS` | `21600` | How often the worker fetches and applies dividends and splits |
| `QUOTE_CACHE_TTL_SECONDS` | `60` | How long a reference quote is reused |
| `QUOTE_MAX_AGE_DAYS` | `7` | Oldest price an order may fill against |

## Web application

`web/` is the browser application: dashboard, market data explorer, strategies with
schema-driven parameter forms, backtests with charts and side-by-side comparison,
paper portfolios with an order ticket and ledger, risk reports and account settings.

```bash
cd web
pnpm install
pnpm dev          # http://localhost:3000, expects the API on http://127.0.0.1:8000
```

The browser never holds a token: the web app keeps the session in httpOnly cookies and
forwards requests to the API from its server. See `web/README.md` for how that works,
its tests and how to deploy it to Vercel.

## Deploy your own

Everything runs on free plans. You need accounts on [Neon](https://neon.com),
[Render](https://render.com) and [Vercel](https://vercel.com), and a fork of this
repository.

The repository includes a [Render](https://render.com) blueprint (`render.yaml`) that
creates the API from the Dockerfile. The database lives outside Render; the live demo
uses [Neon](https://neon.com)'s free plan, which, unlike Render's free Postgres, does not
expire.

1. Create a PostgreSQL 16 database (on Neon: a project, then **Connect** with connection
   pooling off, giving the direct address rather than the `-pooler` one).
2. In the Render dashboard choose **New > Blueprint** and select this repository.
3. Enter the values it asks for: `DATABASE_URL` (the connection string as given; libpq
   options such as `?sslmode=require` are translated for the async driver), and
   `CORS_ORIGINS` and `FRONTEND_BASE_URL`, both the public address of the web
   application (for example `https://quanttrade.vercel.app`).
4. Deploy. The container applies migrations and loads the reference data on start
   (`RUN_MIGRATIONS=true`), then serves on the port Render assigns.

5. Check it: `https://<your-api>.onrender.com/api/v1/health/ready` should report the
   database as connected.
6. In Vercel, import the repository with **Root Directory** `web`, add
   `API_BASE_URL` set to the API's address, and deploy (details in `web/README.md`).
7. Set the API's `CORS_ORIGINS` and `FRONTEND_BASE_URL` on Render to the address Vercel
   gave the site, if you entered a guess in step 3.

From then on every push to `main` deploys both. Operating it (rollbacks, migrations,
backups, rotating secrets) is covered in [docs/runbook.md](docs/runbook.md).

`JWT_SECRET` is generated by Render. The free plans are enough to try it; the free web
service sleeps when idle (so the limit-order matcher pauses too), and Neon's free
database pauses after a few idle minutes, adding a moment to the first request after.

Anywhere else that runs a container works the same way. The image needs
`APP_ENV=production`, `DATABASE_URL`, `JWT_SECRET`, `CORS_ORIGINS` and
`FRONTEND_BASE_URL`; set `RUN_MIGRATIONS=true` unless you run `alembic upgrade head`
as a separate release step, and `FORWARDED_ALLOW_IPS` to your proxy's address (or `*`
if the container is only reachable through it) so rate limits see real client
addresses. To send email, add `EMAIL_BACKEND=smtp` and the `SMTP_*` values, or
`EMAIL_BACKEND=brevo` and `BREVO_API_KEY`; without them verification and
password-reset emails are not delivered. Render's free plan blocks outbound SMTP ports,
so use `brevo` there.

## Background worker

Queued backtests, working orders (resting limits, the rest of partly filled orders)
and dividends and splits are handled by a worker. By default it runs
inside the API process, so there is nothing extra to start. To run it as its own
process (for example to keep heavy backtests away from request handling), set
`WORKER_EMBEDDED=false` for the API and start:

```bash
python -m app.worker
```

Any number of workers can run at once; a job is only ever taken by one of them. A job
left running by a worker that died is marked `FAILED` after `JOB_TIMEOUT_MINUTES`.

## Development

```bash
pytest                  # needs the Postgres container; uses a throwaway schema
ruff check app tests
mypy app
```

Tests never call Yahoo Finance: the provider is replaced by an in-memory fake.

`tests/test_statistical_validation.py` checks every performance and risk statistic
against independent references (the empyrical library, SciPy, closed-form results and
a VaR coverage test); the conventions and tolerances are in
[docs/statistical-validation.md](docs/statistical-validation.md).

`scripts/smoke.py` exercises a running API end to end over HTTP with live provider
data (auth, a backtest, orders, ledger reconciliation, risk, isolation between users
and concurrent orders): `python scripts/smoke.py http://127.0.0.1:8000`. It registers
throwaway users, so use a development database.

GitHub Actions (`.github/workflows/ci.yml`) runs the same checks on every push and
pull request, applies the migrations to an empty database, lints, type-checks, tests
and builds the web application, and then starts the Docker stack and runs the browser
tests against it.

After changing a model, generate and review a migration:

```bash
alembic revision --autogenerate -m "describe the change"
alembic upgrade head
```

Autogenerate does not detect `CHECK` constraints added to existing tables; add those
to the migration by hand.

## Layout

```
app/
  api/            HTTP layer: dependencies, limits, middleware, error mapping, v1 endpoints
  auth/           accounts, sessions and emailed links
  backtesting/    strategy catalogue, engine, metrics, experiment service
  core/           settings, security, rate limits, email, logging, errors, decimal helpers
  db/             engine, session, declarative base
  market_data/    provider interface, Yahoo adapter, validator, calendars, repository
  models/         SQLAlchemy models (the schema source of truth)
  risk/           VaR / expected-shortfall estimators and report service
  schemas/        Pydantic request and response models
  trading/        orders, quotes, portfolio accounting, double-entry ledger
  cli.py          operational commands (seed)
  worker.py       background worker: queued backtests, limit-order matcher
Dockerfile        API image (used by docker-compose.yml and render.yaml)
docker/           container start script
docs/             architecture decisions, runbook, database notes, entity inventory
migrations/       Alembic migrations
scripts/          end-to-end smoke test, OpenAPI export
web/              Next.js web application (see web/README.md)
tests/
```

## Architecture rules

1. Strategies consume normalized market data, never provider-specific payloads.
2. Provider symbols are separate from internal instrument identifiers.
3. Exchange timezone, calendar and currency are explicit reference data.
4. Store financial ledger values using PostgreSQL NUMERIC / Python Decimal.
5. Use NumPy floating point for statistical computation, with explicit conversion at
   financial ledger boundaries.
6. Never use future observations when generating historical signals.
7. Paper trading must remain isolated from real brokerage execution.

See `docs/architecture-decisions.md` for the reasoning behind these and the later
decisions.

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md). Report security problems privately as described
in [SECURITY.md](SECURITY.md). Changes between releases are in
[CHANGELOG.md](CHANGELOG.md).

## Licence

MIT. See `LICENSE`.
