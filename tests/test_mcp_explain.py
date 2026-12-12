"""explain_query: pglast validation (pure) and EXPLAIN against the seeded database."""

from __future__ import annotations

import json

import pglast
import psycopg
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from pglast import ast

from mcp_server.db import connection
from mcp_server.tools.explain import load_restricted_tables, make_explain_query, run_explain
from mcp_server.validate import RejectedQuery, validate_select

REJECTED = {
    "delete": "DELETE FROM shop.orders WHERE id = 1",
    "update": "UPDATE shop.orders SET status = 'paid' WHERE id = 1",
    "insert": "INSERT INTO shop.products (id) VALUES (1)",
    "merge": "MERGE INTO shop.orders o USING shop.orders s ON o.id = s.id WHEN MATCHED THEN DELETE",
    "ddl_drop": "DROP TABLE shop.orders",
    "ddl_create": "CREATE TABLE x (a int)",
    "ddl_create_index": "CREATE INDEX CONCURRENTLY x ON shop.orders (customer_id)",
    "truncate": "TRUNCATE shop.orders",
    "grant": "GRANT SELECT ON shop.customers TO PUBLIC",
    "set": "SET default_transaction_read_only = off",
    "copy": "COPY shop.orders TO STDOUT",
    "multi_statement": "SELECT 1; DROP TABLE x",
    "multi_select": "SELECT 1; SELECT 2",
    "trailing_comment_trick": "SELECT 1; -- harmless\nDELETE FROM shop.orders",
    "explain_analyze": "EXPLAIN ANALYZE SELECT * FROM shop.orders",
    "explain_plain": "EXPLAIN SELECT 1",
    "dml_cte_delete": "WITH x AS (DELETE FROM shop.orders RETURNING id) SELECT * FROM x",
    "dml_cte_update": "WITH x AS (UPDATE shop.orders SET status = 'x' RETURNING id) SELECT 1",
    "dml_cte_insert": "WITH x AS (INSERT INTO shop.products DEFAULT VALUES RETURNING id) SELECT 1",
    "dml_cte_nested_in_subquery": (
        "SELECT * FROM (WITH x AS (DELETE FROM shop.orders RETURNING id) SELECT id FROM x) s"
    ),
    "dml_cte_in_cte": (
        "WITH a AS (WITH b AS (DELETE FROM shop.orders RETURNING id) SELECT id FROM b) "
        "SELECT * FROM a"
    ),
    "select_into": "SELECT id INTO new_table FROM shop.orders",
    "for_update": "SELECT id FROM shop.orders WHERE id = 1 FOR UPDATE",
    "for_share": "SELECT id FROM shop.orders FOR SHARE",
    "for_update_in_subquery": "SELECT * FROM (SELECT id FROM shop.orders FOR UPDATE) s",
    "for_no_key_update_in_cte": "WITH x AS (SELECT id FROM shop.orders FOR NO KEY UPDATE) SELECT 1",
    "empty": "",
    "only_comment": "-- nothing",
    "garbage": "SELEC 1",
}

ACCEPTED = {
    "simple": "SELECT 1",
    "orders_by_customer": (
        "SELECT id, product_id FROM shop.orders WHERE customer_id = 42 ORDER BY created_at DESC"
    ),
    "with_parameter": "SELECT id FROM shop.orders WHERE customer_id = $1",
    "read_only_cte": "WITH x AS (SELECT id FROM shop.orders) SELECT count(*) FROM x",
    "union": "SELECT id FROM shop.orders UNION ALL SELECT id FROM shop.products",
    "trailing_semicolon": "SELECT 1;",
    "function_call": "SELECT pg_terminate_backend(1)",
}


@pytest.mark.parametrize("sql", REJECTED.values(), ids=REJECTED.keys())
def test_validation_rejects(sql: str) -> None:
    with pytest.raises(RejectedQuery):
        validate_select(sql)


@pytest.mark.parametrize("sql", ACCEPTED.values(), ids=ACCEPTED.keys())
def test_validation_accepts(sql: str) -> None:
    validate_select(sql)


def test_validation_deparses_and_detects_parameters() -> None:
    validated = validate_select("SELECT id /* comment */ FROM shop.orders WHERE customer_id = $1;")
    assert validated.sql == "SELECT id FROM shop.orders WHERE customer_id = $1"
    assert validated.has_parameters
    assert not validate_select("SELECT 1").has_parameters


def plan_nodes(node: dict) -> list[dict]:
    nodes = [node]
    for child in node.get("Plans", []):
        nodes.extend(plan_nodes(child))
    return nodes


@pytest.fixture(scope="module")
def explain_query():
    with connection() as conn:
        restricted = load_restricted_tables(conn)
    return make_explain_query(restricted)


def test_explain_shows_seq_scan_on_orders(explain_query) -> None:
    out = explain_query(
        "SELECT id, amount FROM shop.orders WHERE customer_id = 42 ORDER BY created_at DESC"
    )
    (root,) = json.loads(out.plan)
    scans = [n for n in plan_nodes(root["Plan"]) if n["Node Type"] == "Seq Scan"]
    assert scans and scans[0]["Relation Name"] == "orders"
    assert "customer_id = 42" in scans[0]["Filter"]
    assert not out.generic_plan
    assert "Actual Rows" not in out.plan, "plain EXPLAIN must not run the query"


def test_explain_parameterized_statement_uses_generic_plan(explain_query) -> None:
    out = explain_query("SELECT id FROM shop.orders WHERE customer_id = $1")
    assert out.generic_plan
    assert json.loads(out.plan)[0]["Plan"]


def test_explain_rejection_is_a_tool_error(explain_query) -> None:
    with pytest.raises(ToolError, match="query rejected"):
        explain_query("SELECT 1; DROP TABLE x")


def test_explain_pii_column_gives_short_error_with_allowed_columns(explain_query) -> None:
    with pytest.raises(ToolError) as excinfo:
        explain_query("SELECT email FROM shop.customers WHERE id = 1")
    message = str(excinfo.value)
    assert message.startswith("permission denied")
    assert "shop.customers: id, country, created_at" in message
    assert "shop.events: id, customer_id, event_type, processed, created_at" in message


def test_explain_select_star_on_restricted_table_is_denied(explain_query) -> None:
    with pytest.raises(ToolError, match="permission denied"):
        explain_query("SELECT * FROM shop.events")


def test_explain_allowed_columns_of_restricted_table_work(explain_query) -> None:
    out = explain_query("SELECT id, country FROM shop.customers WHERE country = 'KZ'")
    assert json.loads(out.plan)[0]["Plan"]["Relation Name"] == "customers"


class RecordingConnection:
    """A real connection that records every statement executed through it."""

    def __init__(self, conn: psycopg.Connection) -> None:
        self.conn = conn
        self.sent: list[str] = []

    def execute(self, query, params=None):
        text = query if isinstance(query, str) else query.as_string(self.conn)
        self.sent.append(text)
        return self.conn.execute(query, params)


MODEL_TEXT = (
    "/* plan please */ SELECT id, amount FROM shop.orders\n"
    "WHERE customer_id = 42 -- ; DROP TABLE shop.orders\n"
    ";  "
)
RESERIALIZED = "SELECT id, amount FROM shop.orders WHERE customer_id = 42"


def test_postgres_receives_only_the_reserialized_select() -> None:
    with connection() as conn:
        recorder = RecordingConnection(conn)
        out = run_explain(recorder, MODEL_TEXT, restricted=[])

    assert recorder.sent == [f"EXPLAIN (FORMAT JSON) {RESERIALIZED}"]
    assert out.explained_sql == RESERIALIZED
    (sent,) = recorder.sent
    for fragment in ("/*", "--", ";", "DROP"):
        assert fragment not in sent

    statements = pglast.parse_sql(sent)
    assert len(statements) == 1
    explain = statements[0].stmt
    assert isinstance(explain, ast.ExplainStmt)
    assert isinstance(explain.query, ast.SelectStmt)
    assert [option.defname for option in explain.options] == ["format"]


def test_parameterized_statement_is_sent_with_generic_plan_only() -> None:
    with connection() as conn:
        recorder = RecordingConnection(conn)
        run_explain(recorder, "SELECT id FROM shop.orders WHERE customer_id = $1", [])
    assert recorder.sent == [
        "EXPLAIN (FORMAT JSON, GENERIC_PLAN) SELECT id FROM shop.orders WHERE customer_id = $1"
    ]
