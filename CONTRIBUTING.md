# Contributing

Thanks for helping. Issues and pull requests are welcome; for anything larger than a
fix, open an issue first so we can agree on the approach before you spend time on it.

Report security problems privately, as described in [SECURITY.md](SECURITY.md), not in
a public issue.

## Setting up

Follow **Local setup** in the [README](README.md) for the API (Python 3.12, PostgreSQL
16 from `docker compose up -d postgres`) and [web/README.md](web/README.md) for the web
app (Node 24, pnpm). `MARKET_DATA_PROVIDER=synthetic` in `.env` gives repeatable prices
without calling Yahoo Finance.

## Making a change

1. Branch from `main`.
2. Keep the change focused: one fix or feature per pull request.
3. Add or update tests. API behaviour is tested in `tests/`, against a real database
   in a throwaway schema; web components with Vitest next to the code; whole user
   journeys with Playwright in `web/e2e`.
4. If you change a model, add a migration (`alembic revision --autogenerate`) and read
   it: autogenerate misses `CHECK` constraints on existing tables. Migrations should only
   add things; see "Rolling back" in [docs/runbook.md](docs/runbook.md) for why.
5. If you change the API, regenerate the web app's types:
   `python scripts/export_openapi.py`, then `pnpm gen:api` in `web/`.
6. If you make a design decision someone would otherwise have to rediscover, add an
   ADR to [docs/architecture-decisions.md](docs/architecture-decisions.md).
7. Note user-visible changes under `[Unreleased]` in [CHANGELOG.md](CHANGELOG.md).

## Checks

CI runs these on every pull request; run them before pushing:

```bash
ruff check app tests
mypy app
pytest
```

```bash
cd web
pnpm lint && pnpm typecheck && pnpm test && pnpm build
pnpm e2e        # needs the API running; see web/README.md
```

## Style

- Python: `ruff` and `mypy` settle formatting and typing questions. Money is `Decimal`
  and `NUMERIC`, never float; statistics may use NumPy floats and convert at the
  ledger boundary (see Architecture rules in the README).
- TypeScript: ESLint and the type checker. Talk to the API only through the generated
  client in `src/lib/api`.
- Write commit messages that say what changed and why, in the imperative
  ("Add partial fills"), with a short first line.

## Scope

QuantTrade is for research and paper trading. Changes that send orders to a real
broker or handle real money will not be accepted.

By contributing you agree that your work is released under the [MIT licence](LICENSE).
