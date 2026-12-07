# Runbook

How the live service is put together and how to deploy, roll back, migrate, back up
and rotate secrets. Commands assume the repository root and an activated virtualenv.

## What runs where

| Part | Host | Deploys from | Health |
|---|---|---|---|
| Web app (`web/`) | Vercel, project `quanttrade` | every push to `main` (previews for other branches) | the site loads |
| API (`Dockerfile`) | Render web service `quanttrade-api` | every push to `main` (`autoDeploy`) | `GET /api/v1/health/ready` |
| Database | Neon project, branch `production`, PostgreSQL 16 | n/a | `GET /api/v1/health/database` |
| Background worker | inside the API process (`WORKER_EMBEDDED=true`) | with the API | queued backtests finish |

The web app calls the API from its server (`API_BASE_URL` on Vercel), so the browser
never talks to Render directly. On start the API container applies migrations and
loads reference data (`RUN_MIGRATIONS=true`, see `docker/start.sh`), then serves.

Free plans: the Render API sleeps after about 15 idle minutes and takes up to a minute
to wake; while it sleeps the worker sleeps too, so resting limit orders are not
re-priced. Neon pauses compute when idle and resumes on the next connection.

## Checking health

```bash
API=https://quanttrade-api-k8n6.onrender.com/api/v1
curl -s $API/health            # process is up
curl -s $API/health/ready      # process is up and the database answers
```

Logs: Render dashboard, `quanttrade-api`, Logs. In production they are JSON lines; each
carries a `request_id`, which is also returned to clients in the `X-Request-ID` header,
so a user's error report can be matched to its log lines. Errors go to Sentry if
`SENTRY_DSN` is set.

## Deploying

Merge or push to `main`. CI runs; Render and Vercel each build and deploy `main` on
their own (they do not wait for CI, so keep `main` green). A Render deploy only
replaces the running version once the new one passes its health check, so a version
that cannot start (for example a bad `DATABASE_URL`) never takes traffic: the old one
keeps serving and the deploy shows as failed under Events.

To redeploy without a code change (for example after changing an environment
variable): Render dashboard, Manual Deploy, Deploy latest commit.

## Rolling back

- API: Render dashboard, `quanttrade-api`, Events, choose a previous deploy, Rollback.
- Web: Vercel dashboard, Deployments, choose a previous production deployment,
  Instant Rollback.

Then revert the commit on `main`, or the next push deploys it again.

Rolling the API back does not roll the schema back: migrations run forward on start
and an older version keeps the newer schema. That is safe as long as migrations only
add (new tables, nullable or defaulted columns). Ship a change that removes or renames
something in two steps: first code that no longer uses it, then, in a later release,
the migration that drops it.

## Migrations

Created and reviewed as described in the README (Development). They run on deploy. To
run one by hand against a database:

```bash
DATABASE_URL='postgresql://...' alembic upgrade head
DATABASE_URL='postgresql://...' alembic current     # which revision it is on
```

`alembic downgrade -1` exists for every revision but drops what the revision added,
data included. Take a backup first and prefer a new forward migration.

## Backups and restore

Neon keeps history for a short restore window on the free plan (Neon console, the
project, Backup & Restore), which covers recent mistakes but is no archive. Take a
dump before anything risky, and now and then:

```bash
pg_dump "$DATABASE_URL" --format=custom --no-owner -f quanttrade-$(date +%F).dump
```

`pg_dump` must be version 16 or newer. The dump holds password hashes and session
token hashes: keep it private and never attach it to an issue or a CI artifact.

Restore into an empty database that has the schema, then load the data:

```bash
DATABASE_URL='postgresql://...' alembic upgrade head
pg_restore --data-only --no-owner --single-transaction -d "$DATABASE_URL" quanttrade-YYYY-MM-DD.dump
```

## Moving the database

This is how the demo moved from Render's free Postgres to Neon (ADR-020):

1. Create the new database (PostgreSQL 16) and run `alembic upgrade head` on it.
2. Copy the data: `pg_dump --data-only --exclude-table=alembic_version` from the old
   one, then load it into the new one in a single transaction. If the new database
   already holds the seeded reference data, empty those tables first, because orders
   refer to the old database's instrument ids.
3. Compare row counts table by table.
4. Set `DATABASE_URL` on Render to the new address (Neon: the direct one, not
   `-pooler`) and deploy.
5. Register a throwaway account on the live site, confirm it landed in the new
   database, then delete it from Settings.

Anything written between step 2 and step 4 stays behind, so pick a quiet moment.

## Rotating secrets

| Secret | Where | Effect of rotating |
|---|---|---|
| `JWT_SECRET` | Render env | Every access token stops working at once. Sessions survive: refresh tokens are random values stored as hashes, not signed with this secret, so the web app silently gets a new access token. |
| Database password | Neon console, Roles, reset; then `DATABASE_URL` on Render | The API cannot connect until `DATABASE_URL` is updated and redeployed. Update any local `.env` that uses it. |
| `BREVO_API_KEY` (or `SMTP_PASSWORD`) | Render env | Emails fail until updated. Create the new key in Brevo, set it on Render, deploy, then delete the old key. |
| `API_BASE_URL` | Vercel env | Not secret; change it to point the web app at another API, then redeploy the web app. |

After changing a Render variable, deploy (above). After changing a Vercel variable,
redeploy the latest production deployment.

To end every session after a suspected leak, rotate `JWT_SECRET` and revoke all
refresh tokens:

```sql
UPDATE refresh_tokens SET revoked_at = now() WHERE revoked_at IS NULL;
```

One user can do the same for their own account from Settings (sign out everywhere,
or change password).

## Common problems

- **The first request is slow or times out.** The free API was asleep; it wakes within
  a minute. Nothing to fix unless it never answers.
- **Deploy failed, old version still serving.** Read the deploy's log under Events. A
  start-up refusal lists every unsafe production setting at once (a short
  `JWT_SECRET`, `DEBUG=true`, localhost in `CORS_ORIGINS`, and so on).
- **`connect() got an unexpected keyword argument`.** A database URL option asyncpg
  does not know. `sslmode` and `channel_binding` are translated; remove anything else.
- **`prepared statement ... does not exist`.** The URL points at a transaction-mode
  pooler (Neon's `-pooler` address). Use the direct address.
- **Emails are not arriving.** With `EMAIL_BACKEND=console`, emails are only written
  to the log. Render's free plan blocks SMTP ports, so `smtp` times out there; use
  `brevo`. Delivery failures are logged as "Could not send email", with Brevo's reason
  (for example an unverified `EMAIL_FROM`). Check the recipient's spam folder: mail from
  a free-mail sender such as Gmail sent through Brevo often lands there.
- **Backtest stuck in `QUEUED`.** The worker is not running: the API is asleep or
  `WORKER_EMBEDDED=false` without a separate `python -m app.worker`.
