"""explain_query: plain EXPLAIN (FORMAT JSON) of one validated SELECT. Never ANALYZE.

This is the one tool whose SQL text comes from the model. It is validated with the
Postgres parser (mcp_server/validate.py) and what runs is `EXPLAIN (FORMAT JSON) ` plus
SQL deparsed from the validated tree. EXPLAIN without ANALYZE plans the query and does
not execute it, so no function in it runs and no row is read.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import psycopg
from mcp.server.mcpserver.exceptions import ToolError
from psycopg import sql

from mcp_server.db import short_error, tool_connection
from mcp_server.truncate import MAX_OUTPUT_CHARS, ToolOutput, clip_text
from mcp_server.validate import RejectedQuery, ValidatedSelect, validate_select

PLAN_CHARS = MAX_OUTPUT_CHARS - 2_000  # leave room for the other fields


@dataclass(frozen=True)
class RestrictedTable:
    """A table where agent_ro may SELECT only some columns (the rest are PII)."""

    name: str  # schema-qualified
    allowed: tuple[str, ...]
    denied: tuple[str, ...]


# Every table in an application schema where agent_ro lacks SELECT on at least one column.
RESTRICTED_COLUMNS_SQL = """
    SELECT n.nspname || '.' || c.relname AS name,
           array_agg(a.attname ORDER BY a.attnum)
               FILTER (WHERE has_column_privilege(c.oid, a.attnum, 'SELECT')) AS allowed,
           array_agg(a.attname ORDER BY a.attnum)
               FILTER (WHERE NOT has_column_privilege(c.oid, a.attnum, 'SELECT')) AS denied
    FROM pg_class c
    JOIN pg_namespace n ON n.oid = c.relnamespace
    JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
    WHERE c.relkind IN ('r', 'p', 'v', 'm')
      AND n.nspname NOT IN ('pg_catalog', 'information_schema')
      AND n.nspname NOT LIKE 'pg\\_%'
      AND has_schema_privilege(n.oid, 'USAGE')
    GROUP BY n.nspname, c.relname
    HAVING bool_or(NOT has_column_privilege(c.oid, a.attnum, 'SELECT'))
       AND bool_or(has_column_privilege(c.oid, a.attnum, 'SELECT'))
    ORDER BY 1
"""


def load_restricted_tables(conn: psycopg.Connection) -> list[RestrictedTable]:
    rows = conn.execute(RESTRICTED_COLUMNS_SQL).fetchall()
    return [RestrictedTable(r["name"], tuple(r["allowed"]), tuple(r["denied"])) for r in rows]


def columns_text(restricted: list[RestrictedTable]) -> str:
    return "; ".join(f"{t.name}: {', '.join(t.allowed)}" for t in restricted)


BASE_DESCRIPTION = """Show the query plan of one SELECT: plain EXPLAIN (FORMAT JSON). The query is \
planned, never executed (no ANALYZE), so the plan has estimated rows and costs, not timings.

Input: exactly one SELECT statement, without EXPLAIN. Rejected: more than one statement, \
INSERT/UPDATE/DELETE/MERGE, DDL, data-modifying CTEs (WITH x AS (DELETE ...)), \
SELECT ... INTO, FOR UPDATE/FOR SHARE. Text copied from top_slow_queries with $1, $2 is \
accepted and planned as a generic plan; a literal sample value gives a more specific plan.

Look for: Seq Scan on a large table with a selective Filter (missing index), Sort on many \
rows, row estimates far from reality, nested loops over large inputs."""


def build_description(restricted: list[RestrictedTable]) -> str:
    if not restricted:
        return BASE_DESCRIPTION
    return (
        f"{BASE_DESCRIPTION}\n\nPermissions: queries that reference a PII column are "
        "denied. Name columns explicitly; never use SELECT * (it references every column, "
        f"so it is denied on these tables). Allowed columns: {columns_text(restricted)}."
    )


class ExplainOutput(ToolOutput):
    explained_sql: str
    generic_plan: bool
    plan: str  # EXPLAIN (FORMAT JSON) output, compact JSON


def explain_statement(query: ValidatedSelect) -> sql.Composed:
    """The only statement explain_query sends: EXPLAIN plus the re-serialized SELECT."""
    options = "FORMAT JSON, GENERIC_PLAN" if query.has_parameters else "FORMAT JSON"
    return sql.SQL("EXPLAIN ({options}) {query}").format(
        options=sql.SQL(options), query=sql.SQL(query.sql)
    )


def run_explain(
    conn: psycopg.Connection, text: str, restricted: list[RestrictedTable]
) -> ExplainOutput:
    try:
        query = validate_select(text)
    except RejectedQuery as exc:
        raise ToolError(f"query rejected: {exc}") from exc

    statement = explain_statement(query)
    try:
        (plan,) = conn.execute(statement).fetchone().values()
    except psycopg.errors.InsufficientPrivilege as exc:
        raise ToolError(
            "permission denied: the query references a column agent_ro may not read "
            "(PII columns are excluded on purpose). Name only allowed columns, no SELECT *. "
            f"Allowed columns: {columns_text(restricted)}."
        ) from exc
    except psycopg.Error as exc:
        raise ToolError(f"EXPLAIN failed: {short_error(exc)}") from exc

    plan_text, cut = clip_text(json.dumps(plan, separators=(",", ":")), PLAN_CHARS)
    out = ExplainOutput(explained_sql=query.sql, generic_plan=query.has_parameters, plan=plan_text)
    if query.has_parameters:
        out.notes.append("Generic plan: $n parameters were planned without concrete values.")
    if cut:
        out.truncated = True
        out.notes.append(f"Plan JSON cut to {PLAN_CHARS} characters; it is not valid JSON.")
    return out


def make_explain_query(restricted: list[RestrictedTable]):
    """The tool function, closed over the column restrictions read at startup."""

    def explain_query(sql: str) -> ExplainOutput:
        with tool_connection() as conn:
            return run_explain(conn, sql, restricted)

    return explain_query
