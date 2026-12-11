"""Each seeded problem P1-P6 (docs/problems.md) is observable in the running database.

All checks run as agent_ro: if agent_ro cannot see a problem, the agent cannot either.
"""

from __future__ import annotations

from typing import Any

import psycopg

from tests.conftest import wait_for

# Same statement chaos/run.py runs (P6), with a literal customer id.
CUSTOMER_ORDERS_QUERY = (
    "SELECT id, product_id, quantity, amount, status, created_at "
    "FROM shop.orders WHERE customer_id = 42 ORDER BY created_at DESC"
)


def plan_nodes(node: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten an EXPLAIN (FORMAT JSON) plan tree."""
    nodes = [node]
    for child in node.get("Plans", []):
        nodes.extend(plan_nodes(child))
    return nodes


def test_p1_orders_customer_id_has_no_index(agent_ro: psycopg.Connection) -> None:
    leading_columns = agent_ro.execute(
        """
        SELECT a.attname
        FROM pg_index i
        JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
        WHERE i.indrelid = 'shop.orders'::regclass
        """
    ).fetchall()
    assert ("customer_id",) not in leading_columns

    fk_columns = agent_ro.execute(
        """
        SELECT a.attname
        FROM pg_constraint c
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
        WHERE c.conrelid = 'shop.orders'::regclass AND c.contype = 'f'
        """
    ).fetchall()
    assert ("customer_id",) in fk_columns, "the FK exists; only its index is missing"

    (plan,) = agent_ro.execute(f"EXPLAIN (FORMAT JSON) {CUSTOMER_ORDERS_QUERY}").fetchone()
    scans = {(n["Node Type"], n.get("Relation Name")) for n in plan_nodes(plan[0]["Plan"])}
    assert scans & {("Seq Scan", "orders"), ("Parallel Seq Scan", "orders")}, scans


def test_p2_analyst_has_all_privileges_on_customers(agent_ro: psycopg.Connection) -> None:
    privileges = ["SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"]
    rows = agent_ro.execute(
        """
        SELECT p, has_table_privilege('analyst', 'shop.customers', p)
        FROM unnest(%s::text[]) AS p
        """,
        (privileges,),
    ).fetchall()
    assert all(granted for _, granted in rows), rows

    # Visible as a direct grant in the ACL, which is what object_privileges will read.
    # (information_schema.role_table_grants would hide it from agent_ro.)
    direct = agent_ro.execute(
        """
        SELECT count(*)
        FROM pg_class c, aclexplode(c.relacl) acl
        WHERE c.oid = 'shop.customers'::regclass
          AND acl.grantee = 'analyst'::regrole
        """
    ).fetchone()
    assert direct == (len(privileges),)


def test_p3_events_is_bloated_and_never_vacuumed(agent_ro: psycopg.Connection) -> None:
    row = agent_ro.execute(
        """
        SELECT s.n_live_tup, s.n_dead_tup, s.last_vacuum, s.last_autovacuum, c.reloptions
        FROM pg_stat_user_tables s
        JOIN pg_class c ON c.oid = s.relid
        WHERE s.schemaname = 'shop' AND s.relname = 'events'
        """
    ).fetchone()
    assert row is not None
    live, dead, last_vacuum, last_autovacuum, reloptions = row
    assert "autovacuum_enabled=false" in reloptions
    assert last_vacuum is None and last_autovacuum is None
    assert dead / (live + dead) >= 0.3, f"dead ratio too low: live={live} dead={dead}"


def test_p4_products_has_duplicate_indexes(agent_ro: psycopg.Connection) -> None:
    # Duplicates by structure (same table, columns, opclasses, expressions, predicate),
    # not by usage: idx_scan counters reset whenever statistics are reset.
    groups = agent_ro.execute(
        """
        SELECT array_agg(indexrelid::regclass::text ORDER BY indexrelid::regclass::text)
        FROM pg_index
        WHERE indrelid = 'shop.products'::regclass
        GROUP BY indkey::text, indclass::text,
                 coalesce(pg_get_expr(indexprs, indrelid), ''),
                 coalesce(pg_get_expr(indpred, indrelid), '')
        HAVING count(*) > 1
        """
    ).fetchall()
    assert groups == [(["shop.products_sku_idx", "shop.products_sku_lookup_idx"],)]


def test_p5_session_blocked_by_idle_in_transaction(agent_ro: psycopg.Connection) -> None:
    def blocked_pair() -> tuple[str, str, str] | None:
        """a session on shop.orders blocked by an idle-in-transaction session"""
        return agent_ro.execute(
            """
            SELECT waiter.query, blocker.state, blocker.query
            FROM pg_stat_activity waiter
            JOIN pg_stat_activity blocker
              ON blocker.pid = ANY (pg_blocking_pids(waiter.pid))
            WHERE waiter.wait_event_type = 'Lock'
              AND blocker.state = 'idle in transaction'
              AND waiter.query ILIKE '%%shop.orders%%'
            """
        ).fetchone()

    waiter_query, blocker_state, blocker_query = wait_for(blocked_pair)
    assert waiter_query.startswith("UPDATE shop.orders")
    assert blocker_query.startswith("UPDATE shop.orders")
    assert blocker_state == "idle in transaction"


def test_p6_customer_orders_query_tops_pg_stat_statements(agent_ro: psycopg.Connection) -> None:
    def top_statement() -> tuple[str, int, str] | None:
        """the chaos query is app_user's top statement by total time with >= 3 calls"""
        # Scoped to the application role: a heavy manual query by another role (e.g. an
        # admin's check as postgres) must not make this test fail.
        row = agent_ro.execute(
            """
            SELECT s.query, s.calls, r.rolname
            FROM pg_stat_statements s
            JOIN pg_roles r ON r.oid = s.userid
            WHERE r.rolname = 'app_user'
            ORDER BY s.total_exec_time DESC
            LIMIT 1
            """
        ).fetchone()
        return row if row and "customer_id = $1" in row[0] and row[1] >= 3 else None

    query, _calls, role = wait_for(top_statement)
    assert role == "app_user"
    assert "<insufficient privilege>" not in query, "agent_ro must see query text"

    # One entry, not split by parameter type (see chaos/run.py).
    (entries,) = agent_ro.execute(
        "SELECT count(*) FROM pg_stat_statements WHERE query = %s", (query,)
    ).fetchone()
    assert entries == 1
