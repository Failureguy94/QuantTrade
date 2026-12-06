# Changelog

Notable changes to QuantTrade. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow
[Semantic Versioning](https://semver.org/). The HTTP API is versioned separately by its
path (`/api/v1`); a breaking API change would get a new path, not just a new release.

## [Unreleased]

### Added

- Partial fills limited by traded volume. A portfolio's fills in one instrument against
  the same daily bar may take up to `PAPER_VOLUME_PARTICIPATION` (default 10%) of its
  volume; the rest of a larger order stays `PARTIALLY_FILLED` and the worker fills it as
  more volume trades. Trades record their bar (`quote_as_of`). The rest of a partly
  filled order that can no longer be paid for is cancelled, keeping what filled. In the
  web app, partly filled orders show how much has filled and can be cancelled (ADR-023).

- Trading instruments priced in another currency (lifts the single-currency rule).
  Fills are converted into the portfolio's currency at the latest daily exchange rate
  from the provider (Yahoo `INRUSD=X`, or the inverse pair), recorded on the trade as
  `fx_rate` and kept in a new `fx_rates` table, which also serves as the fallback when
  the provider is down. Positions gain `book_cost` in the portfolio's currency, and the
  ledger reconciles against it exactly (no rounding tolerance any more). Realised
  results on foreign positions are split between `REALIZED_PNL` (price) and a new
  `FX_PNL` account (exchange rate). Valuations and risk reports convert at current and
  historical rates. The web app offers every instrument and shows prices in their own
  currency with the rate used (ADR-022).

- Paper short selling, per portfolio (`allow_short`, off by default). Selling beyond
  the holding opens a short position; 150% of its opening value is held from cash as
  collateral (`PAPER_SHORT_MARGIN_RATE`); buying covers it, and one order can flip a
  position from long to short or back. The ledger gains a `SHORT_POSITIONS` account and
  reconciles longs and shorts separately; the valuation reports `cash_reserved`. In the
  web app: a switch when opening a portfolio and on the order ticket, short positions
  labelled, and the collateral shown under cash. Borrowing is free and there are no
  margin calls (ADR-021).

### Changed

- Dependencies: pandas 3, pytest 9, pytest-asyncio 1, mypy 2 are now allowed (tested
  together, and live Yahoo data through pandas 3 matches pandas 2); GitHub Actions
  updated; `@testing-library/jest-dom` 8; `@types/node` 24 to match the Node runtime.
  `sentry-sdk` stays on 2.x: 3.x removes an option the API passes.

## [1.0.0] - 2026-12-05

First release, running at https://quanttrade-ten.vercel.app.

### API

- Reference data for several markets: exchanges, instruments and provider symbols,
  loaded by `python -m app.cli seed`.
- Market data through a provider interface: Yahoo Finance, and a synthetic provider for
  development and tests. Strict OHLCV validation, a candle store and a SHA-256
  fingerprint of every dataset served. Requires sign-in.
- Accounts: Argon2id password hashing, short-lived JWT access tokens with rotating
  refresh tokens, email verification, password reset, lockout after repeated failed
  sign-ins, sign out everywhere, password change and account deletion.
- Strategies: a catalogue of built-in strategy types with JSON-schema parameters; user
  strategies are stored as immutable parameter versions.
- Backtests: a bar-driven engine with next-open fills, commission, slippage, optional
  shorting and performance metrics, stored as reproducible experiments. Long runs are
  queued and run by a background worker with progress reporting.
- Paper trading: market and limit orders, an order state machine with event history,
  idempotent submission, positions, cash, and a worker that re-prices resting limit
  orders.
- Accounting: a double-entry ledger behind every cash and position change, with a
  reconciliation endpoint.
- Risk: historical, parametric and Monte Carlo Value-at-Risk and expected shortfall for
  portfolios and backtests.
- Operations: production settings checks, rate limits, request size limits, per-user
  run limits, JSON logs with request ids, liveness and readiness checks, optional
  Sentry, and a Docker image that migrates and seeds on start.

### Web app

- Next.js application: dashboard, market data explorer, strategies with forms
  generated from each type's schema, backtests with charts and side-by-side
  comparison, paper portfolios with an order ticket and ledger, risk reports and
  account settings. Light and dark themes.
- Sessions live in httpOnly cookies; the app's server forwards requests to the API, so
  the browser never holds a token.
- Unit tests (Vitest) and browser tests (Playwright, with axe accessibility checks)
  that walk a new user through the whole product.

### Deployment and project

- API on Render (`render.yaml`), web app on Vercel, database on Neon. Database URLs
  with libpq options such as `?sslmode=require` are accepted as given.
- CI: lint, types, migrations from scratch, API tests, web checks and build, and the
  Docker stack with browser tests. CodeQL and Dependabot.
- Runbook, contributing guide and security policy.

[Unreleased]: https://github.com/Failureguy94/QuantTrade/compare/v1.0.0...HEAD
[1.0.0]: https://github.com/Failureguy94/QuantTrade/releases/tag/v1.0.0
