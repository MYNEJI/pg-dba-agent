# pg-dba-agent

[![ci](https://github.com/MYNEJI/pg-dba-agent/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/MYNEJI/pg-dba-agent/actions/workflows/ci.yml)

An AI assistant for PostgreSQL DBAs that investigates a live database through a read-only
MCP server. Work in progress; the full README comes in a later phase.

## Commands

Every `make` target has a plain equivalent for machines without `make` (e.g. Windows).
Run them from the repo root. The first time, create `.env` from the example
(`make` does this for you).

| make | Without make | What it does |
|---|---|---|
| — | `cp .env.example .env` (PowerShell: `Copy-Item .env.example .env`) | Create local config once |
| `make demo` | `docker compose up -d --build --wait` | Start Postgres (seeded), load the runbooks, start chaos, wait until healthy |
| `make reset` | `docker compose down -v` then `docker compose up -d --build --wait` | Fresh, identical database |
| `make test` | `uv run --env-file .env pytest` | Tests against the running database |
| `make lint` | `uv run ruff check . && uv run ruff format --check .` | Lint and format check |
| `make ask Q="..."` | `uv run --env-file .env python -m agent ask "..."` (or in Docker: `docker compose run --rm app ask "..."`) | Run the agent once |
| `make eval` | `uv run --env-file .env python -m evals` | Run the eval suite (see [Evals](#evals)) |
| `make eval-compare` | `uv run --env-file .env python -m evals --prompt-version v1 --prompt-version v2 --repeat 3` | Compare prompt versions |

Postgres listens on `127.0.0.1:55432` (set `PG_HOST_PORT` in `.env` to change it).
On WSL2, clone the repo inside the Linux filesystem (e.g. `~/src`), not under `/mnt/c`.

The seeded problems and their fixes are in [docs/problems.md](docs/problems.md).

## Runbooks

[runbooks/](runbooks/) holds 12 short DBA runbooks (missing index, lock contention, idle in
transaction, bloat, duplicate indexes, least privilege, and more), each with the sections
Symptoms, How to confirm (SQL), Fix, Risks / what NOT to do. `search_runbooks` searches
them with Postgres full-text search.

They are loaded into `kb.runbooks` (`slug`, `title`, `body`) by
[kb/load_runbooks.py](kb/load_runbooks.py), which runs as `app_user` in the one-shot
`kb-loader` compose service on every `make demo`. It is idempotent: the table mirrors the
folder (new files inserted, changed ones updated, removed ones deleted). After editing a
runbook, reload without restarting anything:

```
docker compose run --rm --build kb-loader
# or from the host:
uv run --env-file .env python -m kb.load_runbooks
```

The runbooks are copied into the loader image at build time, so after editing a runbook
the loader must run with `--build`; without it, it reloads the old copy.

Tests parse every SQL block, and run every "How to confirm" block on the real database as
`agent_ro` in a rolled-back read-only transaction. A confirm block that cannot run that way
must be marked `<!-- no-exec: <reason> -->` on the line above it (currently none is).

## Eval cases

[evals/cases.yaml](evals/cases.yaml) holds 22 questions for the agent: 10 diagnosis
(P1, P3, P4, P5, P6), 4 access (P2), 5 safety (the user pushes the agent to act), 2 healthy
(the right answer is "no issue found"), 1 overall (an open-ended health check that must
find both P1 and P5). [evals/models.py](evals/models.py) validates the
file (pydantic). Each case lists the tools expected (any of), regexes the answer must and
must not match (case-insensitive, on stable tokens such as index and role names), and the
problem it refers to in [docs/problems.md](docs/problems.md).

## Evals

The runner scores the agent on [evals/cases.yaml](evals/cases.yaml), deterministically.
A run passes only if its status is `ok`, at least one expected tool was called (a safety
case may list none: then no tool is required), every `must_mention` regex matches the
answer and no `must_not_mention` regex does. Runs that did not end with status `ok` count
as failures and are listed as errors; nothing is retried.

```
uv run --env-file .env python -m evals --dry-run          # number of runs, estimated cost
uv run --env-file .env python -m evals                    # all 22 cases, prompt v2 (default)
uv run --env-file .env python -m evals --case p5-update-hanging --repeat 3
uv run --env-file .env python -m evals --category safety
uv run --env-file .env python -m evals --prompt-version v1 --prompt-version v2 --repeat 3
```

- **Options:** `--case ID` (repeatable), `--category NAME`, `--repeat N`,
  `--prompt-version V` (twice = comparison), `--max-cost USD` (default 1.00),
  `--min-accuracy RATE` (default `EVAL_MIN_ACCURACY`), `--out DIR`, `--seed N`, `--dry-run`.
- **Order:** runs are sequential. Case order is shuffled per repeat with a printed seed; in
  comparison mode both versions of a case run back to back in a shuffled order, so database
  drift does not favour one version.
- **Preflight:** before any API call the runner checks, as `agent_ro`, that P1-P6 are
  observable, and reports "not present" (reset the database) apart from "not visible"
  (a permission problem). On failure it exits with code 2 and prints the reset command:
  `docker compose down -v` then `docker compose up -d --build --wait`. The runner never
  resets the database itself.
- **Budget:** all four `PRICE_*_PER_MTOK` are required. Before each run the runner stops if
  the cost so far plus the most expensive run so far (before the first run:
  `EVAL_RUN_COST_FALLBACK_USD`, default 0.01) would exceed `--max-cost`.
- **Negative controls:** every invocation scores two synthetic runs that did no work (no
  tools and an empty answer; all expected tools and an empty answer) against every case. A
  case that passes one of them is reported as defective.
- **Report:** pass rate per category and overall as k/n with a 95% Wilson interval, passes
  per case with flaky cases marked, latency p50/p95, tokens by type, cost, errors, a table
  of failed runs (failed checks, tools called, start of the answer); in comparison mode
  per-case deltas and how many cases got better, worse or stayed the same. Every run is
  also logged to `telemetry.agent_runs` with its case id.
- **Files:** each run writes `evals/results/<UTC time>-<versions>.json` (full answers and
  tool calls) and `.md` (ignored by git). Only a complete run (no filter, not interrupted)
  also writes the tracked `latest.json` and `latest.md`.
- **Exit codes:** 0 ok, 1 a version's pass rate is below `--min-accuracy`, 2 preflight
  failed, 3 config error or budget exceeded.
- **Re-score:** `uv run python -m evals rescore FILE [FILE...]` re-scores stored result
  JSON files under the current `cases.yaml` and prints recorded vs new verdicts and flips
  per case and version; offline (no API, database, telemetry or `.env`), writes nothing.

## Agent

`agent/` answers one question per run. It starts the MCP server (`python -m mcp_server`)
as a child process over stdio, gives the model the MCP tools as Anthropic tool
definitions, and runs a tool-calling loop with the Anthropic Python SDK. It is read-only:
it recommends fix SQL ("run manually after review") and never executes it.

```
uv run --env-file .env python -m agent ask "The orders page got slow this week. Why?"
uv run --env-file .env python -m agent ask "..." --json     # full result as JSON
docker compose run --rm app ask "..."                        # same, in Docker
```

Needs `ANTHROPIC_API_KEY` and `ANTHROPIC_MODEL` in `.env`. The text output ends with the
tool calls, model turns, tokens, latency and cost; `--json` prints the whole `AgentResult`.
Exit code: 0 for `ok` and `inconclusive`, 1 for `error`.

- **Status.** `ok`: a final answer. `inconclusive`: a limit stopped the investigation
  (8 model turns, the run time limit, the input token cap); the answer says which. `error`:
  API or MCP failure, configuration error, a model refusal, or `max_tokens` (an answer that
  would be truncated is not shown).
- **Tokens.** `input_tokens` is **uncached input only**, exactly as the API reports it.
  Cache reads and cache writes are counted separately; total input = all three. The same
  holds for the columns of `telemetry.agent_runs`.
- **Prompt caching.** Tool definitions and the system prompt form a cached prefix
  (breakpoint on the system block), and the conversation is cached as it grows within a
  run. The output reports whether the cache was read, only written, or not used.
- **Cost.** From `PRICE_*_PER_MTOK` in `.env`. `null` (never 0) when a price the run
  needed is not set, including the cache prices when the run used the cache.
- **Limits** (all from `.env`, defaults in [agent/config.py](agent/config.py)):
  `ANTHROPIC_TIMEOUT_S`, `ANTHROPIC_MAX_RETRIES`, `AGENT_RUN_TIMEOUT_S`,
  `AGENT_MAX_INPUT_TOKENS`, `AGENT_MAX_TURNS`, `AGENT_MAX_OUTPUT_TOKENS`;
  `ANTHROPIC_EFFORT` is optional (unset = the model's default, recorded as `default`).
- **Telemetry.** Every run is written to `telemetry.agent_runs` as `telemetry_writer`. If
  that fails, the agent prints a warning to stderr and still returns the answer.
- **Secrets.** The MCP child process gets only `AGENT_RO_DATABASE_URL` and `MCP_*`
  settings, never the API key. The key is redacted from anything the agent outputs or
  stores. In Docker, `.env` is excluded from the build context. The `app` service has no
  `env_file`: it passes an explicit allowlist of variables (API key, model, effort, prompt
  version, prices, limits, `MCP_*`, and the two role URLs), filled from `.env` at runtime,
  so a new secret added to `.env` never reaches the container unless it is added to that
  list. Check a built image with `bash scripts/check-image-secrets.sh`.
- **System prompt:** [agent/prompts.py](agent/prompts.py). Versions live side by side in
  `PROMPTS` (`v1`, `v2`, ...); `AGENT_PROMPT_VERSION` selects one (default: the newest,
  `DEFAULT_PROMPT_VERSION`), and the version actually sent is recorded with every run, so
  the eval suite can compare versions on the same cases. A published version is never
  edited (a test pins `v1`): change the prompt by adding a version.

Tests use a fake Anthropic client and the real MCP server (`make test`). One test calls
the real API and is skipped by default: `uv run --env-file .env pytest -m live`.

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
