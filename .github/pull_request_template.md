## What and why

<!-- What this changes and the reason. Link the issue it closes: "Closes #123". -->

## How it was tested

<!-- Tests added or changed, and anything checked by hand. -->

## Checklist

- [ ] `ruff check app tests`, `mypy app` and `pytest` pass
- [ ] Web: `pnpm lint`, `pnpm typecheck`, `pnpm test` and `pnpm build` pass (if `web/` changed)
- [ ] Migration added and reviewed (if a model changed)
- [ ] `openapi.json` and the web app's API types regenerated (if the API changed)
- [ ] `CHANGELOG.md` updated under `[Unreleased]` (if users will notice)
