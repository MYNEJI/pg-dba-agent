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

## MCP server

`mcp_server/` is a stdio MCP server (Python `mcp` SDK 2.x, where FastMCP is called
`MCPServer`). It is the only component that reads Postgres for the agent.

| Tool | What it returns |
|---|---|
| `top_slow_queries(limit)` | Top statements by total time from `pg_stat_statements`: role, calls, mean/total ms, rows, query text |
| `current_locks()` | Blocked sessions paired with their blockers (`pg_blocking_pids`), state, query, transaction age |
| `table_stats(schema)` | Size, live/dead tuples, dead ratio, last (auto)vacuum/analyze, seq vs index scans, flags |
| `index_usage(schema)` | Unused indexes and duplicate indexes (same table, columns, opclasses, predicate) |
| `explain_query(sql)` | Plain `EXPLAIN (FORMAT JSON)` of one validated SELECT; never `ANALYZE` |
| `object_privileges(schema, table)` | Table and column ACLs, and every role's effective privileges with their source |
| `search_runbooks(query)` | Full-text search over `kb.runbooks`, top 3 with excerpts |

Run it by hand (it waits for MCP messages on stdin; logs go to stderr):

```
uv run --env-file .env python -m mcp_server
```

Claude Code in this repo picks it up from [.mcp.json](.mcp.json) (approve the `pg-dba`
server when asked). It needs `.env` and a running database (`make demo`).

Every tool output is limited to 50 rows and 16,000 characters, query text to 500
characters; the output says when something was cut (`truncated`, `notes`).

`table_stats` flags are **heuristics**, meant to point the model at tables worth a closer
look, not verdicts. Defaults (in [mcp_server/config.py](mcp_server/config.py), overridable
from `.env`): dead tuple ratio >= 20% with >= 1000 dead tuples (`MCP_DEAD_RATIO_FLAG`,
`MCP_DEAD_TUPLES_FLAG`); sequential-scan flag for tables with >= 100,000 live rows and
>= 20 sequential scans, more sequential than index scans (`MCP_LARGE_TABLE_ROWS`,
`MCP_MIN_SEQ_SCANS`). The 20-scan minimum keeps a few maintenance scans from raising the
flag; the thresholds in use are repeated in each `table_stats` output.

## Safety model (short version)

The agent reads the database only through the MCP server, which connects as `agent_ro`
and refuses to start as any other role.

- **What actually prevents writes:** `agent_ro` has no write privileges anywhere (SELECT
  only); no tool accepts arbitrary SQL; `explain_query` accepts exactly one plain SELECT,
  checked with the Postgres parser (`pglast`), and never runs `EXPLAIN ANALYZE`.
- **`explain_query` validation.** Rejected anywhere in the parse tree: any statement other
  than SELECT (DML, DDL, `EXPLAIN`, data-modifying CTEs such as
  `WITH x AS (DELETE ...) SELECT ...`), `SELECT ... INTO`, and `FOR UPDATE`/`FOR SHARE`.
  What reaches Postgres is SQL deparsed from the validated tree, not the model's text.
- **Parser version.** `pglast` 8.9 (pinned) embeds a newer PostgreSQL parser than the
  PostgreSQL 16 server. This is safe because the check and the execution use the same
  text: the validated tree is re-serialized and exactly that text, prefixed with
  `EXPLAIN (FORMAT JSON)`, is sent (a test records the statement actually sent and parses
  it back to one `EXPLAIN` of one `SELECT`). Syntax that the newer parser accepts but
  PostgreSQL 16 does not is rejected by the server with a syntax error; it cannot change
  what the statement does.
  Function calls are deliberately not filtered: plain `EXPLAIN` plans a query without
  executing it, so `SELECT pg_terminate_backend(...)` or `SELECT set_config(...)` does
  nothing. A denylist would be incomplete by nature; instead, tests prove that such calls
  have no effect, with a positive control showing the same call run directly does.
- **Guardrails, not barriers:** `default_transaction_read_only`, `statement_timeout`,
  `lock_timeout` and `idle_in_transaction_session_timeout` are set on the role, and again by
  the MCP server for each session; the server also opens every transaction as
  `READ ONLY` and uses at most 2 connections. They catch mistakes in our own tools, but any
  session can `SET` them, so they are not what stops a hostile session.
- **No access to PII columns.** `agent_ro` has column-level SELECT on `shop.customers`
  (`id`, `country`, `created_at`) and on `shop.events` (all but `payload`). This also hides
  their sample values in `pg_stats`. As a result `explain_query` cannot plan a query that
  touches a PII column. That is intentional: plain `EXPLAIN` requires SELECT on every
  referenced column, and the agent does not need PII to diagnose performance.
- **Query text of other sessions is visible.** `agent_ro` is a member of `pg_monitor`, which
  exposes the SQL text of every session in `pg_stat_activity` and `pg_stat_statements`.
  Text with literal values (an email in a `WHERE` clause) can reach the model. Tools
  truncate query text to 500 characters, which limits volume, not exposure.
- **Planning can touch table pages.** `explain_query` reads no rows, but for a range
  predicate on an indexed column the planner may read the index's extreme values, which
  can visit a few heap pages of that table (and prune them). On `shop.events` this could
  lower the dead-tuple count of the seeded bloat problem slightly.
