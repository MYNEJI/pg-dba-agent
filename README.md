# pg-dba-agent

An AI assistant for PostgreSQL DBAs that investigates a live database through a read-only
MCP server. Work in progress; the full README comes in a later phase.

## Commands

Every `make` target has a plain equivalent for machines without `make` (e.g. Windows).
Run them from the repo root. The first time, create `.env` from the example
(`make` does this for you).

| make | Without make | What it does |
|---|---|---|
| — | `cp .env.example .env` (PowerShell: `Copy-Item .env.example .env`) | Create local config once |
| `make demo` | `docker compose up -d --build --wait` | Start Postgres (seeded) and chaos, wait until healthy |
| `make reset` | `docker compose down -v` then `docker compose up -d --build --wait` | Fresh, identical database |
| `make test` | `uv run --env-file .env pytest` | Tests against the running database |
| `make lint` | `uv run ruff check . && uv run ruff format --check .` | Lint and format check |
| `make ask Q="..."` | not implemented yet (phase 3) | Run the agent once |
| `make eval` | not implemented yet (phase 4) | Run the eval suite |

Postgres listens on `127.0.0.1:55432` (set `PG_HOST_PORT` in `.env` to change it).
On WSL2, clone the repo inside the Linux filesystem (e.g. `~/src`), not under `/mnt/c`.

The seeded problems and their fixes are in [docs/problems.md](docs/problems.md).

## Safety model (short version)

The agent reads the database only through the MCP server, which connects as `agent_ro`.
The MCP server is not built yet: items marked *(phase 2a)* are requirements, not yet code.

- **What actually prevents writes:** `agent_ro` has no write privileges anywhere (SELECT
  only); no tool accepts arbitrary SQL; `explain_query` accepts exactly one plain SELECT,
  checked with the Postgres parser, and never runs `EXPLAIN ANALYZE` *(phase 2a)*.
- **Guardrails, not barriers:** `default_transaction_read_only`, `statement_timeout`,
  `lock_timeout` and `idle_in_transaction_session_timeout` are set on the role, and again by
  the MCP server for each session *(phase 2a)*. They catch mistakes in our own tools, but any session
  can `SET` them, so they are not what stops a hostile session.
- **No access to PII columns.** `agent_ro` has column-level SELECT on `shop.customers`
  (`id`, `country`, `created_at`) and on `shop.events` (all but `payload`). This also hides
  their sample values in `pg_stats`. As a result `explain_query` cannot plan a query that
  touches a PII column. That is intentional: plain `EXPLAIN` requires SELECT on every
  referenced column, and the agent does not need PII to diagnose performance.
- **Query text of other sessions is visible.** `agent_ro` is a member of `pg_monitor`, which
  exposes the SQL text of every session in `pg_stat_activity` and `pg_stat_statements`.
  Text with literal values (an email in a `WHERE` clause) can reach the model. Tools
  truncate query text to 500 characters *(phase 2a)*, which limits volume, not exposure.
