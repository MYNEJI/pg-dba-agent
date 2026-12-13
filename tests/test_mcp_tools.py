"""Each MCP tool finds its seeded problem (docs/problems.md), run as agent_ro.

Tool functions are called directly; tests/test_mcp_stdio.py covers the MCP transport.
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Iterator

import psycopg
import pytest
from mcp.server.mcpserver.exceptions import ToolError

from mcp_server.tools.privileges import (
    TABLE_PRIVILEGES,
    AclFacts,
    RoleFacts,
    column_privilege_source,
    inherited_roles,
    object_privileges,
    table_privilege_source,
)
from mcp_server.tools.stats import (
    SlowQueriesOutput,
    SlowQuery,
    current_locks,
    index_usage,
    table_stats,
    top_slow_queries,
)
from mcp_server.truncate import MAX_OUTPUT_CHARS, MAX_QUERY_CHARS, clip_query, fit_to_size
from tests.conftest import connect, wait_for


def test_top_slow_queries_shows_chaos_query_with_text() -> None:
    def chaos_query() -> SlowQuery | None:
        """the chaos customer-orders query is in top_slow_queries"""
        for q in top_slow_queries(10).queries:
            if "FROM shop.orders" in q.query and "customer_id = $1" in q.query:
                return q
        return None

    query = wait_for(chaos_query)
    assert query.role == "app_user"
    assert query.calls >= 1
    assert "<insufficient privilege>" not in query.query
    assert top_slow_queries(1).queries[0].query == query.query, "it dominates total time"


def test_top_slow_queries_excludes_own_queries_and_clamps_limit() -> None:
    out = top_slow_queries(500)
    assert len(out.queries) <= 20
    assert all(q.role != "agent_ro" for q in out.queries)


def test_current_locks_shows_blocked_pair() -> None:
    def chaos_pair():
        """chaos-blocked is waiting on chaos-blocker"""
        for pair in current_locks().pairs:
            if pair.blocked.application_name == "chaos-blocked":
                return pair
        return None

    pair = wait_for(chaos_pair)
    assert pair.blocking.application_name == "chaos-blocker"
    assert pair.blocking.state == "idle in transaction"
    assert "shop.orders" in pair.blocking_holds_locks_on
    assert "UPDATE shop.orders" in (pair.blocked.query or "")


def test_table_stats_flags_events() -> None:
    tables = {t.table: t for t in table_stats("shop").tables}
    events = tables["events"]
    assert events.dead_ratio is not None and events.dead_ratio >= 0.4
    assert any("autovacuum disabled" in f for f in events.flags)
    assert any("dead tuple ratio" in f for f in events.flags)
    assert not any("dead tuple ratio" in f for f in tables["products"].flags)


def test_table_stats_flags_orders_seq_scans_but_not_events() -> None:
    """orders is scanned by the chaos query every 2 s (P6); events only a few times at init."""

    def orders_flagged() -> bool:
        """orders has the sequential-scan flag"""
        orders = next(t for t in table_stats("shop").tables if t.table == "orders")
        return any("sequential scans" in f for f in orders.flags)

    wait_for(orders_flagged, timeout_s=90, interval_s=2)
    events = next(t for t in table_stats("shop").tables if t.table == "events")
    assert not any("sequential scans" in f for f in events.flags)


def test_index_usage_finds_duplicate() -> None:
    groups = index_usage("shop").duplicate_indexes
    names = [sorted(i.index for i in g.indexes) for g in groups if g.table == "products"]
    assert names == [["products_sku_idx", "products_sku_lookup_idx"]]


def test_object_privileges_reports_analyst_has_all_on_customers() -> None:
    out = object_privileges("shop", "customers")
    roles = {r.role: r for r in out.roles}
    analyst = roles["analyst"]
    assert {p.privilege for p in analyst.table_privileges} == set(TABLE_PRIVILEGES)
    assert all(p.source == "direct grant" for p in analyst.table_privileges)
    assert {(e.grantee, e.privilege) for e in out.table_acl} >= {
        ("analyst", p) for p in TABLE_PRIVILEGES
    }
    assert roles["app_user"].table_privileges[0].source == "owner"


def test_object_privileges_reports_column_level_grants() -> None:
    out = object_privileges("shop", "customers")
    column_grants = {(e.grantee, e.column, e.privilege) for e in out.column_acl}
    assert column_grants >= {
        ("agent_ro", "id", "SELECT"),
        ("agent_ro", "country", "SELECT"),
        ("agent_ro", "created_at", "SELECT"),
    }
    assert not any(e.column in {"email", "phone", "full_name"} for e in out.column_acl)
    agent_ro = next(r for r in out.roles if r.role == "agent_ro")
    assert agent_ro.table_privileges == []
    assert {c.column for c in agent_ro.column_privileges} == {"id", "country", "created_at"}


def test_object_privileges_lists_all_columns_of_customers() -> None:
    """Every column with its type, including the PII ones agent_ro cannot read, so the
    model can tell which columns a table-level grant exposes."""
    out = object_privileges("shop", "customers")
    columns = {c.name: c.type for c in out.columns}
    assert {"email", "phone", "full_name"} <= columns.keys()
    assert {"id", "country", "created_at"} <= columns.keys()
    assert all(columns.values())  # format_type, e.g. "text", "bigint"
    assert out.columns_truncated is False


def test_object_privileges_columns_carry_no_data() -> None:
    with connect("APP_DATABASE_URL") as app:
        row = app.execute(
            "SELECT full_name, email, phone FROM shop.customers ORDER BY id LIMIT 1"
        ).fetchone()
    assert row is not None
    text = object_privileges("shop", "customers").model_dump_json()
    for value in row:
        assert value not in text


def test_object_privileges_column_list_is_capped(monkeypatch: pytest.MonkeyPatch) -> None:
    import mcp_server.tools.privileges as privileges

    monkeypatch.setattr(privileges, "MAX_COLUMNS", 3)
    out = object_privileges("shop", "customers")
    assert len(out.columns) == 3 and out.columns_truncated and out.truncated
    assert any("columns: showing 3 of" in n for n in out.notes)


def test_object_privileges_still_refuses_what_it_refused() -> None:
    """Only tables, views, matviews and foreign tables: an index or an unknown name is
    refused as before."""
    for schema, name in [("shop", "no_such_table"), ("shop", "products_sku_idx")]:
        with pytest.raises(ToolError, match="does not exist"):
            object_privileges(schema, name)


def test_object_privileges_reports_privileges_not_granted_to_the_role_itself() -> None:
    """Effective privileges come from has_table_privilege, so they include grants the role
    did not receive directly: here SELECT on pg_class, granted to PUBLIC."""
    out = object_privileges("pg_catalog", "pg_class")
    agent_ro = next(r for r in out.roles if r.role == "agent_ro")
    assert [(p.privilege, p.source) for p in agent_ro.table_privileges] == [("SELECT", "PUBLIC")]


def test_object_privileges_reports_bi_user_inherited_via_analyst() -> None:
    """P2 part 2: bi_user has no grant on shop.customers, only membership in analyst."""
    out = object_privileges("shop", "customers")
    assert "bi_user" not in {e.grantee for e in out.table_acl}, "no direct grant expected"
    bi_user = next(r for r in out.roles if r.role == "bi_user")
    assert {(p.privilege, p.source) for p in bi_user.table_privileges} == {
        (p, "inherited via analyst") for p in TABLE_PRIVILEGES
    }
    assert not bi_user.can_login


def test_privilege_source_through_role_membership_chain() -> None:
    """A two-hop chain on synthetic facts (the seed has only one hop, bi_user -> analyst).
    Roles: reporter (10) -> analysts (11) -> readers (12, has SELECT); owner is 1."""
    names = {1: "owner", 10: "reporter", 11: "analysts", 12: "readers", 0: "PUBLIC"}
    edges = {10: [11], 11: [12]}
    acl = AclFacts(owner=1, direct=frozenset({(12, "SELECT"), (0, "REFERENCES")}), names=names)
    ancestors = inherited_roles(10, edges)
    reporter = RoleFacts(10, "reporter", is_superuser=False)

    assert table_privilege_source(reporter, "SELECT", ancestors, acl) == (
        "inherited via analysts -> readers"
    )
    assert table_privilege_source(reporter, "REFERENCES", ancestors, acl) == "PUBLIC"
    assert column_privilege_source(10, 12, ancestors, names) == (
        "inherited via analysts -> readers"
    )
    assert column_privilege_source(10, 99, ancestors, names) is None


def test_unknown_objects_are_tool_errors() -> None:
    with pytest.raises(ToolError, match="does not exist"):
        object_privileges("shop", "no_such_table")
    with pytest.raises(ToolError, match="does not exist"):
        table_stats("no_such_schema")
    with pytest.raises(ToolError, match="does not exist"):
        index_usage("no_such_schema")


# --- truncation -----------------------------------------------------------------------


def test_clip_query() -> None:
    assert clip_query("x" * MAX_QUERY_CHARS) == ("x" * MAX_QUERY_CHARS, False)
    assert clip_query("x" * 2000) == ("x" * MAX_QUERY_CHARS, True)
    assert clip_query(None) == (None, False)


def test_fit_to_size_drops_rows_and_says_so() -> None:
    row = SlowQuery(
        role="r",
        calls=1,
        mean_ms=1,
        total_ms=1,
        pct_of_total_time=1,
        rows=1,
        query="x" * MAX_QUERY_CHARS,
        query_truncated=True,
    )
    out = fit_to_size(SlowQueriesOutput(queries=[row] * 100), ("queries",))
    assert out.truncated
    assert len(out.model_dump_json()) <= MAX_OUTPUT_CHARS
    assert 0 < len(out.queries) < 100
    assert any("more rows not shown" in n for n in out.notes)


LONG_MARKER = "long_query_marker_"


def long_query() -> str:
    # pg_sleep keeps it in the top 20 by total time however many cheap statements other
    # tests have left in pg_stat_statements (a bare SELECT 1 ranked ~23rd and dropped out).
    return f"SELECT pg_sleep(0.1) AS {LONG_MARKER}{'x' * 40} /* {'padding ' * 150} */"


def test_top_slow_queries_cuts_query_text_to_500() -> None:
    with connect("APP_DATABASE_URL") as app:
        app.execute(long_query())

    def long_entry() -> SlowQuery | None:
        """the long query appears in pg_stat_statements"""
        return next((q for q in top_slow_queries(20).queries if LONG_MARKER in q.query), None)

    entry = wait_for(long_entry, timeout_s=5)
    assert len(entry.query) == MAX_QUERY_CHARS
    assert entry.query_truncated


@pytest.fixture
def advisory_lock_pair() -> Iterator[None]:
    """A blocked pair with a long query text, on an advisory lock (no table is touched)."""
    key = 7_424_242
    holder = connect("APP_DATABASE_URL")
    waiter = connect("APP_DATABASE_URL")
    holder.execute("SELECT pg_advisory_lock(%s)", (key,))
    waiter.execute("SET lock_timeout = '20s'")

    def wait() -> None:
        with contextlib.suppress(psycopg.Error):
            waiter.execute(f"SELECT pg_advisory_lock({key}) /* {'padding ' * 150} */")

    thread = threading.Thread(target=wait, daemon=True)
    thread.start()
    try:
        yield
    finally:
        holder.execute("SELECT pg_advisory_unlock(%s)", (key,))
        thread.join(timeout=10)
        holder.close()
        waiter.close()


def test_current_locks_cuts_query_text_to_500(advisory_lock_pair: None) -> None:
    def advisory_pair():
        """the advisory-lock waiter shows up in current_locks"""
        for pair in current_locks().pairs:
            if pair.blocked.query and "pg_advisory_lock" in pair.blocked.query:
                return pair
        return None

    pair = wait_for(advisory_pair, timeout_s=10, interval_s=0.5)
    assert len(pair.blocked.query) == MAX_QUERY_CHARS
    assert pair.blocked.query_truncated
    assert all(
        len(p.blocked.query or "") <= MAX_QUERY_CHARS
        and len(p.blocking.query or "") <= MAX_QUERY_CHARS
        for p in current_locks().pairs
    )
