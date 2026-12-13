-- 03_roles.sql: roles, telemetry and kb schemas, and exactly the privileges in CLAUDE.md.
-- Passwords come from the container environment through psql's \getenv; if one is
-- missing, the variable stays unset and the CREATE ROLE fails, so init fails loudly.

\set ON_ERROR_STOP on

\getenv app_user_password APP_USER_PASSWORD
\getenv agent_ro_password AGENT_RO_PASSWORD
\getenv telemetry_writer_password TELEMETRY_WRITER_PASSWORD

-- Only the roles below may connect; nothing else inherits CONNECT through PUBLIC.
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', current_database()) \gexec

-- app_user: owner of the application schemas. Used by chaos and the runbook loader.
CREATE ROLE app_user LOGIN PASSWORD :'app_user_password';
SELECT format('GRANT CONNECT ON DATABASE %I TO app_user', current_database()) \gexec

ALTER SCHEMA shop OWNER TO app_user;
ALTER TABLE shop.customers OWNER TO app_user;
ALTER TABLE shop.products  OWNER TO app_user;
ALTER TABLE shop.orders    OWNER TO app_user;
ALTER TABLE shop.events    OWNER TO app_user;

-- kb: runbooks for search_runbooks. The table is created by the loader (as app_user).
CREATE SCHEMA kb AUTHORIZATION app_user;

-- agent_ro: the only role the MCP server uses.
-- The guarantee is the privileges: SELECT only, no write privileges anywhere.
-- The settings below are guardrails against mistakes in our own tools, not a barrier:
-- any session can SET them back. The MCP server also sets them per session.
CREATE ROLE agent_ro LOGIN CONNECTION LIMIT 10 PASSWORD :'agent_ro_password';
SELECT format('GRANT CONNECT ON DATABASE %I TO agent_ro', current_database()) \gexec
GRANT pg_monitor TO agent_ro;
ALTER ROLE agent_ro SET default_transaction_read_only = on;
ALTER ROLE agent_ro SET statement_timeout = '5s';
ALTER ROLE agent_ro SET lock_timeout = '1s';
ALTER ROLE agent_ro SET idle_in_transaction_session_timeout = '10s';

GRANT USAGE ON SCHEMA shop, kb TO agent_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA shop TO agent_ro;

-- No access to PII columns. Plain EXPLAIN needs SELECT on every column a query touches,
-- and pg_stats shows real sample values (histograms, most common values) for any column
-- the role can SELECT. Column-level grants close both: explain_query cannot plan queries
-- that touch PII columns (intentional), and their pg_stats rows are hidden.
--   shop.customers: full_name, email, phone are PII.
--   shop.events:    payload is free-form jsonb (session tokens here; often IPs or
--                   emails in real systems), treated as PII.
--   shop.orders, shop.products: no PII columns (orders.customer_id is a pseudonymous key).
REVOKE SELECT ON shop.customers FROM agent_ro;
GRANT SELECT (id, country, created_at) ON shop.customers TO agent_ro;
REVOKE SELECT ON shop.events FROM agent_ro;
GRANT SELECT (id, customer_id, event_type, processed, created_at) ON shop.events TO agent_ro;

-- Tables app_user creates later in kb (kb.runbooks) are readable by agent_ro.
-- Deliberately not for shop: a new shop table must be reviewed for PII and granted by hand.
ALTER DEFAULT PRIVILEGES FOR ROLE app_user IN SCHEMA kb GRANT SELECT ON TABLES TO agent_ro;

-- telemetry: one row per agent run, written by telemetry_writer (INSERT only).
CREATE SCHEMA telemetry;
CREATE TABLE telemetry.agent_runs (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    started_at      timestamptz NOT NULL DEFAULT now(),
    question        text        NOT NULL,
    answer          text,
    status          text        NOT NULL,   -- ok | inconclusive | error
    error           text,
    model           text        NOT NULL,
    prompt_version  text        NOT NULL,
    tool_calls      jsonb       NOT NULL DEFAULT '[]'::jsonb,
    model_turns     integer     NOT NULL,
    input_tokens    integer     NOT NULL,
    output_tokens   integer     NOT NULL,
    cache_read_input_tokens     integer NOT NULL DEFAULT 0,
    cache_creation_input_tokens integer NOT NULL DEFAULT 0,
    latency_ms      integer     NOT NULL,
    cost_usd        numeric(12,6),          -- NULL when prices are not configured
    eval_case_id    text                    -- set when the run comes from the eval suite
);
COMMENT ON COLUMN telemetry.agent_runs.input_tokens IS
    'Uncached input tokens only, summed over all model turns (raw API usage.input_tokens). '
    'Total input = input_tokens + cache_read_input_tokens + cache_creation_input_tokens.';
COMMENT ON COLUMN telemetry.agent_runs.output_tokens IS
    'Output tokens summed over all model turns (API usage.output_tokens).';
COMMENT ON COLUMN telemetry.agent_runs.cache_read_input_tokens IS
    'Input tokens served from the prompt cache, summed over all model turns '
    '(API usage.cache_read_input_tokens). Not included in input_tokens.';
COMMENT ON COLUMN telemetry.agent_runs.cache_creation_input_tokens IS
    'Input tokens written to the prompt cache, summed over all model turns '
    '(API usage.cache_creation_input_tokens). Not included in input_tokens.';
COMMENT ON COLUMN telemetry.agent_runs.cost_usd IS
    'Cost from the PRICE_* settings; NULL when a needed price is not set (never 0 for unknown).';

CREATE ROLE telemetry_writer LOGIN PASSWORD :'telemetry_writer_password';
SELECT format('GRANT CONNECT ON DATABASE %I TO telemetry_writer', current_database()) \gexec
GRANT USAGE ON SCHEMA telemetry TO telemetry_writer;
GRANT INSERT ON telemetry.agent_runs TO telemetry_writer;

-- Start pg_stat_statements empty: the bulk inserts above would otherwise dominate it
-- and hide the live slow query (P6). Table statistics (dead tuples, P3) are kept.
SELECT pg_stat_statements_reset();
