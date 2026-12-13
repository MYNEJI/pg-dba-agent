# CLAUDE.md — pg-dba-agent

## What this project is

An AI assistant for PostgreSQL DBAs. A user asks a question in natural language
("why are queries on orders slow?", "who can read table customers?"). An agent
investigates the live database through a read-only MCP server and answers with
evidence from the database (numbers, plans, grants) plus a recommended fix taken
from a runbook. The agent never changes the database.

This is a portfolio project. Correctness, safety and a reproducible one-command
setup matter more than the number of features.

## Architecture

| Path | Purpose |
|---|---|
| `db/init/` | SQL the postgres image runs on first start: schema and data, seeded problems, roles |
| `chaos/` | Small Python service that creates live problems (a blocking transaction, a repeated slow query) |
| `mcp_server/` | MCP server (Python `mcp` SDK 2.x `MCPServer`, formerly FastMCP; stdio). The only component that reads Postgres for the agent |
| `agent/` | CLI agent: Anthropic Python SDK tool-calling loop, connects to the MCP server as an MCP client, logs every run to `telemetry.agent_runs` |
| `runbooks/` | 12 markdown runbooks, loaded into `kb.runbooks` and searched with Postgres full-text search |
| `evals/` | Question dataset (YAML) and a runner that scores answers and reports accuracy, latency, tokens, cost |
| `grafana/` | Provisioned datasource and dashboard over `telemetry.agent_runs` (stretch goal) |
| `docs/problems.md` | Answer key: every seeded problem, how to detect it, the expected fix |
| `docs/agent-log.md` | My log of agent mistakes. **Written by me only** |

Docker Compose services: `postgres`, `chaos`, `app` (agent + MCP server in one image), `grafana` (stretch).

## Tech stack

Python 3.12, uv, `mcp` 2.x (`MCPServer`, the renamed FastMCP), `pglast` (pinned), `anthropic`, `psycopg` 3, `pydantic`, `pytest`, `ruff`,
Docker Compose, GitHub Actions, PostgreSQL 16 with `pg_stat_statements`.

## Safety rules (non-negotiable)

1. The MCP server connects only as role `agent_ro`: member of `pg_monitor`, SELECT on app
   schemas except PII columns, no write privileges anywhere, `CONNECTION LIMIT 10`. The
   superuser is never used by the MCP server or the agent.
   PII columns (`shop.customers.full_name/email/phone`, `shop.events.payload`) are excluded
   with column-level grants, so their sample values do not appear in `pg_stats`.
   Consequence, intentional: `explain_query` cannot plan a query that touches a PII column
   (plain EXPLAIN needs SELECT on every column it references). A new `shop` table gets no
   automatic grant: review it for PII and grant columns by hand.
   The guarantees are: (a) `agent_ro` has no write privileges, (b) no tool accepts arbitrary
   SQL (`explain_query` is the one deliberate, validated exception, rule 2), (c)
   `explain_query` validates its input with the Postgres parser (`pglast`).
   The settings `default_transaction_read_only = on`, `statement_timeout = 5s`,
   `lock_timeout = 1s`, `idle_in_transaction_session_timeout = 10s` are guardrails against
   mistakes in our own tools, not a barrier against a hostile session: any session can
   `SET` them. They are set on the role and again by the MCP server for every session,
   which also forces a read-only transaction.
2. No tool accepts arbitrary SQL. Every tool runs a fixed query. Values go through psycopg
   parameters, identifiers through `psycopg.sql.Identifier`. Never build SQL with f-strings
   from user or model input.
   The one deliberate exception is `explain_query`, which takes model-written SQL. It is
   allowed only through these layers, all required: (1) `pglast` parses the text; exactly one
   statement, a plain `SelectStmt`, and nowhere in the tree another statement type,
   `INTO` or a locking clause (rule 3); (2) the validated tree is re-serialized, and only
   that text, prefixed with `EXPLAIN (FORMAT JSON)`, is sent: comments, semicolons and
   anything else from the model's text never reach Postgres (a test records the statement
   actually sent); (3) plain EXPLAIN plans without executing, so functions in the query
   (`pg_terminate_backend`, `set_config`) do not run; tests prove this with positive
   controls, and there is deliberately no function denylist; (4) it runs as `agent_ro` in a
   read-only transaction with timeouts, so even a parser bug cannot write. `pglast` is
   pinned to an exact version because this rule depends on it. No other tool may accept
   SQL text.
3. `explain_query` runs plain `EXPLAIN (FORMAT JSON)`, never `ANALYZE`. It accepts exactly
   one SELECT statement and rejects everything else: multiple statements, DML, DDL,
   data-modifying CTEs (`WITH x AS (DELETE ...) SELECT ...`), `SELECT ... INTO`, `FOR UPDATE`.
   Its tool description tells the model that queries touching PII columns are denied, lists
   the columns it may use for `shop.customers` and `shop.events`, and says to name columns
   explicitly, never `SELECT *`, so the model does not waste turns on permission errors.
   A test checks that the listed columns match `agent_ro`'s column grants in `03_roles.sql`.
4. The agent recommends fixes (`CREATE INDEX CONCURRENTLY ...`, `pg_terminate_backend(...)`,
   `REVOKE ...`) but never executes them. There is no write tool. Recommended SQL is
   labelled "run manually after review".
5. Telemetry is written by a separate role `telemetry_writer` that can only INSERT into
   `telemetry.agent_runs`. Grafana reads with its own read-only role.
6. Tool output is truncated (row count and characters) before it goes to the model.
7. Secrets come only from env (`.env`, never committed). The Postgres port is bound to
   `127.0.0.1`. Passwords in `.env` use letters and digits only, no special characters
   (they are embedded in connection URLs).
8. No MCP tool reads application tables (`shop.*`). Tools read only system catalogs and
   statistics views (plus `kb.runbooks` for `search_runbooks`). Reading `shop.events` could
   prune dead tuples and change the P3 numbers.

## Conventions

- English for code, comments, commits and docs.
- Type hints everywhere. Pydantic models for tool outputs and eval cases.
- Small functions, no premature abstraction. Do not add a dependency without saying why.
- Conventional commits: `feat:`, `fix:`, `test:`, `docs:`, `chore:`.
- Model name and prices come from env/config (`ANTHROPIC_MODEL`, `PRICE_INPUT_PER_MTOK`,
  `PRICE_OUTPUT_PER_MTOK`), never hard-coded in logic.
- Files use LF line endings (`.gitattributes`: `* text=auto eol=lf`). The project must work
  on Linux and on Windows 11 with WSL2.

## Commands

| Command | What it does |
|---|---|
| `make demo` | `docker compose up -d --build`, wait until healthy |
| `make reset` | `docker compose down -v` then `make demo` (fresh, identical database) |
| `make test` | `uv run pytest` |
| `make lint` | `uv run ruff check . && uv run ruff format --check .` |
| `make ask Q="..."` | Run the agent once |
| `make eval` | Run the eval suite. Every run writes timestamped files to `evals/results/` (ignored by git); only a complete run (no `--case`/`--category` filter, not interrupted, preflight passed, not `--dry-run`) also writes the tracked `evals/results/latest.json` and `latest.md` |
| `make eval-compare` | The eval suite on prompt v1 and v2, `--repeat 3`, with per-case deltas |
| `uv run python -m evals rescore FILE...` | Re-score stored eval result files under the current `cases.yaml` (offline, no API, writes nothing) |

Every `make` target must also be documented in the README as a plain `docker compose` /
`uv run` command, because Windows users may not have `make`.

## Dev machine

- Windows 11 + Docker Desktop.
- `make` is not installed: use the plain commands from the README.
- A local Postgres occupies port 5432, so the compose Postgres is on host port 55432
  (`PG_HOST_PORT`).
- `python` on PATH is the Microsoft Store stub: always use `uv run` (`uv run python ...`).

## Definition of done (every task)

- `make lint` and `make test` pass.
- New behaviour has a test. MCP tools are tested against the real seeded database
  (the compose `postgres` service), not mocks.
- You ran it and showed me the real output. "It should work" is not done.
- You list what you did NOT do, what you are unsure about, and any shortcuts you took.

## How to work with me

- Reply to me in Russian in chat (plans, explanations, reports, questions). Everything in
  the repository stays in English: code, comments, commit messages, docs, README, tool
  descriptions, the agent's system prompt.
- For any task bigger than one file: propose a short plan first and wait for my OK.
- If a requirement is ambiguous or looks wrong, ask. Do not guess silently.
- Never edit `docs/agent-log.md`. You may suggest an entry in chat.
- Never weaken a safety rule or edit a test/eval case just to make it pass. If a rule
  blocks you, stop and tell me.
- Never fabricate results, numbers or eval scores. Every number in docs must come from
  a real run.
