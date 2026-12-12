"""Tools over statistics views and catalogs: slow queries, locks, tables, indexes.

None of them reads application tables (CLAUDE.md rule 8). Docstrings of the public
functions are the tool descriptions the model sees.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

import psycopg
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel, Field

from mcp_server import config
from mcp_server.db import tool_connection
from mcp_server.truncate import MAX_ROWS, ToolOutput, clip_query, fit_to_size, note_row_limit

# --- top_slow_queries ---------------------------------------------------------------


class SlowQuery(BaseModel):
    role: str
    calls: int
    mean_ms: float
    total_ms: float
    pct_of_total_time: float | None
    rows: int
    query: str
    query_truncated: bool


class SlowQueriesOutput(ToolOutput):
    queries: list[SlowQuery]


TOP_SLOW_QUERIES_SQL = """
    SELECT r.rolname AS role,
           s.calls,
           round(s.mean_exec_time::numeric, 2)::float8 AS mean_ms,
           round(s.total_exec_time::numeric, 1)::float8 AS total_ms,
           round((100 * s.total_exec_time
                  / nullif(sum(s.total_exec_time) OVER (), 0))::numeric, 1)::float8
               AS pct_of_total_time,
           s.rows,
           s.query,
           count(*) OVER () AS total_count
    FROM pg_stat_statements s
    JOIN pg_roles r ON r.oid = s.userid
    WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND r.rolname <> current_user
    ORDER BY s.total_exec_time DESC
    LIMIT %(limit)s
"""


def collect_slow_queries(conn: psycopg.Connection, limit: int) -> SlowQueriesOutput:
    limit = max(1, min(limit, 20))
    rows = conn.execute(TOP_SLOW_QUERIES_SQL, {"limit": limit}).fetchall()
    queries = []
    for row in rows:
        text, cut = clip_query(row["query"])
        queries.append(
            SlowQuery(
                role=row["role"],
                calls=row["calls"],
                mean_ms=row["mean_ms"],
                total_ms=row["total_ms"],
                pct_of_total_time=row["pct_of_total_time"],
                rows=row["rows"],
                query=text or "",
                query_truncated=cut,
            )
        )
    out = SlowQueriesOutput(
        queries=queries,
        notes=[
            "Statements are normalized: $1, $2 stand for literal values. "
            "This MCP server's own queries are excluded."
        ],
    )
    note_row_limit(out, len(queries), rows[0]["total_count"] if rows else 0, "statements")
    return fit_to_size(out, ("queries",))


def top_slow_queries(limit: Annotated[int, Field(ge=1, le=20)] = 10) -> SlowQueriesOutput:
    """Top statements by total execution time, from pg_stat_statements (this database).

    For each: role that ran it, calls, mean and total execution time in ms, share of total
    time, rows returned, and the normalized query text ($1, $2 instead of literals; cut to
    500 characters). Use this first for "why is X slow?". To see a statement's plan, pass
    its text to explain_query ($1 parameters are fine there).
    """
    with tool_connection() as conn:
        return collect_slow_queries(conn, limit)


# --- current_locks --------------------------------------------------------------------


class SessionInfo(BaseModel):
    pid: int
    user: str | None
    application_name: str | None
    state: str | None
    query: str | None
    query_truncated: bool


class BlockedPair(BaseModel):
    blocked: SessionInfo
    blocked_for_s: float | None
    waiting_for_lock: str | None  # locktype and mode, e.g. "transactionid ShareLock"
    waiting_on_relation: str | None
    blocking: SessionInfo
    blocking_transaction_age_s: float | None
    blocking_state_age_s: float | None
    blocking_holds_locks_on: list[str]


class LocksOutput(ToolOutput):
    pairs: list[BlockedPair]


CURRENT_LOCKS_SQL = """
    SELECT w.pid AS w_pid, w.usename AS w_user, w.application_name AS w_app,
           w.state AS w_state, w.query AS w_query,
           extract(epoch FROM now() - w.query_start)::float8 AS blocked_for_s,
           wl.locktype || ' ' || wl.mode AS waiting_for_lock,
           wl.relation::regclass::text AS waiting_on_relation,
           b.pid AS b_pid, b.usename AS b_user, b.application_name AS b_app,
           b.state AS b_state, b.query AS b_query,
           extract(epoch FROM now() - b.xact_start)::float8 AS blocking_transaction_age_s,
           extract(epoch FROM now() - b.state_change)::float8 AS blocking_state_age_s,
           array(SELECT DISTINCT l.relation::regclass::text
                 FROM pg_locks l JOIN pg_class c ON c.oid = l.relation
                 WHERE l.pid = b.pid AND l.granted AND l.locktype = 'relation'
                   AND c.relkind IN ('r', 'p')
                 ORDER BY 1) AS blocking_holds_locks_on,
           count(*) OVER () AS total_count
    FROM pg_stat_activity w
    CROSS JOIN LATERAL unnest(pg_blocking_pids(w.pid)) AS bp(pid)
    JOIN pg_stat_activity b ON b.pid = bp.pid
    LEFT JOIN LATERAL (
        SELECT l.locktype, l.mode, l.relation
        FROM pg_locks l WHERE l.pid = w.pid AND NOT l.granted LIMIT 1
    ) wl ON true
    ORDER BY blocked_for_s DESC NULLS LAST, w.pid, b.pid
    LIMIT %(limit)s
"""


def _session(row: dict, prefix: str) -> SessionInfo:
    text, cut = clip_query(row[f"{prefix}_query"])
    return SessionInfo(
        pid=row[f"{prefix}_pid"],
        user=row[f"{prefix}_user"],
        application_name=row[f"{prefix}_app"],
        state=row[f"{prefix}_state"],
        query=text,
        query_truncated=cut,
    )


def collect_locks(conn: psycopg.Connection) -> LocksOutput:
    rows = conn.execute(CURRENT_LOCKS_SQL, {"limit": MAX_ROWS}).fetchall()
    pairs = [
        BlockedPair(
            blocked=_session(row, "w"),
            blocked_for_s=row["blocked_for_s"],
            waiting_for_lock=row["waiting_for_lock"],
            waiting_on_relation=row["waiting_on_relation"],
            blocking=_session(row, "b"),
            blocking_transaction_age_s=row["blocking_transaction_age_s"],
            blocking_state_age_s=row["blocking_state_age_s"],
            blocking_holds_locks_on=row["blocking_holds_locks_on"],
        )
        for row in rows
    ]
    out = LocksOutput(pairs=pairs)
    if not pairs:
        out.notes.append("No session is currently blocked by another session.")
    note_row_limit(out, len(pairs), rows[0]["total_count"] if rows else 0, "blocked pairs")
    return fit_to_size(out, ("pairs",))


def current_locks() -> LocksOutput:
    """Sessions that are blocked right now, each paired with the session blocking it
    (pg_blocking_pids).

    For both sides: pid, user, application_name, state and current or last query (cut to
    500 characters). Also how long the blocked session has waited, which lock it waits
    for, how old the blocker's transaction is, and which tables the blocker holds locks on.
    A blocker in state "idle in transaction" holds its locks until it commits or rolls back.
    """
    with tool_connection() as conn:
        return collect_locks(conn)


# --- shared: schema argument ---------------------------------------------------------------


def require_schema(conn: psycopg.Connection, schema: str) -> None:
    found = conn.execute("SELECT 1 FROM pg_namespace WHERE nspname = %s", (schema,)).fetchone()
    if found is None:
        raise ToolError(f"schema {schema!r} does not exist")


# --- table_stats ---------------------------------------------------------------------


class TableStats(BaseModel):
    table: str
    total_size: str
    total_bytes: int
    live_tuples: int
    dead_tuples: int
    dead_ratio: float | None
    last_vacuum: datetime | None
    last_autovacuum: datetime | None
    last_analyze: datetime | None
    last_autoanalyze: datetime | None
    seq_scans: int
    seq_tuples_read: int
    index_scans: int | None
    reloptions: list[str]
    flags: list[str]


class TableStatsOutput(ToolOutput):
    schema_name: str
    tables: list[TableStats]


TABLE_STATS_SQL = """
    SELECT s.relname AS table,
           pg_total_relation_size(s.relid) AS total_bytes,
           pg_size_pretty(pg_total_relation_size(s.relid)) AS total_size,
           s.n_live_tup AS live_tuples, s.n_dead_tup AS dead_tuples,
           round(s.n_dead_tup::numeric / nullif(s.n_live_tup + s.n_dead_tup, 0), 3)::float8
               AS dead_ratio,
           s.last_vacuum, s.last_autovacuum, s.last_analyze, s.last_autoanalyze,
           s.seq_scan AS seq_scans, s.seq_tup_read AS seq_tuples_read, s.idx_scan AS index_scans,
           coalesce(c.reloptions, '{}') AS reloptions,
           count(*) OVER () AS total_count
    FROM pg_stat_user_tables s
    JOIN pg_class c ON c.oid = s.relid
    WHERE s.schemaname = %(schema)s
    ORDER BY total_bytes DESC, s.relname
    LIMIT %(limit)s
"""


def table_flags(row: dict) -> list[str]:
    flags = []
    options = {opt.split("=", 1)[0]: opt.split("=", 1)[-1].lower() for opt in row["reloptions"]}
    if options.get("autovacuum_enabled") in {"false", "off", "no", "0"}:
        flags.append("autovacuum disabled on this table")
    ratio = row["dead_ratio"] or 0
    if ratio >= config.DEAD_RATIO_FLAG and row["dead_tuples"] >= config.DEAD_TUPLES_FLAG:
        flags.append(f"high dead tuple ratio ({ratio:.0%}): table is bloated, needs VACUUM")
    if (
        row["live_tuples"] >= config.LARGE_TABLE_ROWS
        and row["seq_scans"] >= config.MIN_SEQ_SCANS
        and row["seq_scans"] > (row["index_scans"] or 0)
    ):
        flags.append("large table read mostly by sequential scans: look for a missing index")
    return flags


def collect_table_stats(conn: psycopg.Connection, schema: str) -> TableStatsOutput:
    require_schema(conn, schema)
    rows = conn.execute(TABLE_STATS_SQL, {"schema": schema, "limit": MAX_ROWS}).fetchall()
    tables = [
        TableStats(**{k: v for k, v in row.items() if k != "total_count"}, flags=table_flags(row))
        for row in rows
    ]
    out = TableStatsOutput(
        schema_name=schema,
        tables=tables,
        notes=[
            "Counters (scans, tuples) are cumulative since the last statistics reset; "
            "live/dead tuple counts are estimates.",
            "Flags are heuristics, not verdicts. Thresholds: dead ratio >= "
            f"{config.DEAD_RATIO_FLAG:.0%} with >= {config.DEAD_TUPLES_FLAG} dead tuples; "
            f"sequential-scan flag for >= {config.LARGE_TABLE_ROWS} live rows, "
            f">= {config.MIN_SEQ_SCANS} sequential scans and more sequential than index scans.",
        ],
    )
    note_row_limit(out, len(tables), rows[0]["total_count"] if rows else 0, "tables")
    return fit_to_size(out, ("tables",))


def table_stats(schema: str = "shop") -> TableStatsOutput:
    """Per-table health for one schema: total size (with indexes and TOAST), live and dead
    tuples, dead ratio, last manual/auto VACUUM and ANALYZE, sequential vs index scans,
    and table storage options.

    `flags` are heuristic hints: autovacuum disabled on the table, a high dead tuple ratio
    (bloat), and large tables read mostly by sequential scans (often a missing index). The
    thresholds used are listed in `notes`. Largest tables first.
    """
    with tool_connection() as conn:
        return collect_table_stats(conn, schema)


# --- index_usage ---------------------------------------------------------------------


class IndexInfo(BaseModel):
    index: str
    size: str
    index_scans: int
    definition: str
    backs_constraint: bool


class UnusedIndex(IndexInfo):
    table: str


class DuplicateGroup(BaseModel):
    table: str
    indexes: list[IndexInfo]


class IndexUsageOutput(ToolOutput):
    schema_name: str
    stats_since: datetime | None
    unused_indexes: list[UnusedIndex]
    duplicate_indexes: list[DuplicateGroup]


UNUSED_INDEXES_SQL = """
    SELECT ui.relname AS table, ui.indexrelname AS index,
           pg_size_pretty(pg_relation_size(ui.indexrelid)) AS size,
           ui.idx_scan AS index_scans, pg_get_indexdef(ui.indexrelid) AS definition,
           false AS backs_constraint,
           count(*) OVER () AS total_count
    FROM pg_stat_user_indexes ui
    JOIN pg_index i ON i.indexrelid = ui.indexrelid
    WHERE ui.schemaname = %(schema)s
      AND ui.idx_scan = 0
      AND NOT i.indisunique AND NOT i.indisprimary
      AND NOT EXISTS (SELECT 1 FROM pg_constraint con WHERE con.conindid = i.indexrelid)
    ORDER BY pg_relation_size(ui.indexrelid) DESC, ui.indexrelname
    LIMIT %(limit)s
"""

# Same table, same key columns/expressions, operator classes, collations and predicate.
DUPLICATE_INDEXES_SQL = """
    SELECT t.relname AS table,
           json_agg(json_build_object(
               'index', ic.relname,
               'size', pg_size_pretty(pg_relation_size(i.indexrelid)),
               'index_scans', coalesce(ui.idx_scan, 0),
               'definition', pg_get_indexdef(i.indexrelid),
               'backs_constraint',
                   EXISTS (SELECT 1 FROM pg_constraint con WHERE con.conindid = i.indexrelid)
           ) ORDER BY ic.relname) AS indexes,
           count(*) OVER () AS total_count
    FROM pg_index i
    JOIN pg_class ic ON ic.oid = i.indexrelid
    JOIN pg_class t ON t.oid = i.indrelid
    JOIN pg_namespace n ON n.oid = t.relnamespace
    LEFT JOIN pg_stat_user_indexes ui ON ui.indexrelid = i.indexrelid
    WHERE n.nspname = %(schema)s
    GROUP BY t.relname, i.indrelid, i.indkey::text, i.indclass::text, i.indcollation::text,
             coalesce(pg_get_expr(i.indexprs, i.indrelid), ''),
             coalesce(pg_get_expr(i.indpred, i.indrelid), '')
    HAVING count(*) > 1
    ORDER BY t.relname
    LIMIT %(limit)s
"""


def collect_index_usage(conn: psycopg.Connection, schema: str) -> IndexUsageOutput:
    require_schema(conn, schema)
    params = {"schema": schema, "limit": MAX_ROWS}
    unused_rows = conn.execute(UNUSED_INDEXES_SQL, params).fetchall()
    dup_rows = conn.execute(DUPLICATE_INDEXES_SQL, params).fetchall()
    stats_since = conn.execute(
        "SELECT stats_reset FROM pg_stat_database WHERE datname = current_database()"
    ).fetchone()["stats_reset"]
    out = IndexUsageOutput(
        schema_name=schema,
        stats_since=stats_since,
        unused_indexes=[
            UnusedIndex(**{k: v for k, v in r.items() if k != "total_count"}) for r in unused_rows
        ],
        duplicate_indexes=[
            DuplicateGroup(table=r["table"], indexes=r["indexes"]) for r in dup_rows
        ],
        notes=[
            "unused_indexes: idx_scan = 0 since stats_since (null = never reset), excluding "
            "unique, primary-key and constraint indexes. Scans on replicas are not counted.",
            "duplicate_indexes: same table, same columns/expressions, operator classes, "
            "collations and predicate. Keep one (prefer one that backs a constraint).",
        ],
    )
    total_unused = unused_rows[0]["total_count"] if unused_rows else 0
    note_row_limit(out, len(unused_rows), total_unused, "unused indexes")
    total_dups = dup_rows[0]["total_count"] if dup_rows else 0
    note_row_limit(out, len(dup_rows), total_dups, "duplicate groups")
    return fit_to_size(out, ("unused_indexes", "duplicate_indexes"))


def index_usage(schema: str = "shop") -> IndexUsageOutput:
    """Index problems in one schema: unused indexes (never scanned since the statistics
    reset, excluding unique/primary-key/constraint indexes) and duplicate indexes (two or
    more indexes on the same table with the same columns, operator classes and predicate).

    Each index comes with its size, scan count and CREATE INDEX definition. Does not report
    missing indexes: for that, use explain_query on the slow statement.
    """
    with tool_connection() as conn:
        return collect_index_usage(conn, schema)
