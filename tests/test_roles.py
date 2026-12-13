"""Roles from db/init/03_roles.sql have exactly the privileges CLAUDE.md describes."""

from __future__ import annotations

import psycopg
import pytest

from tests.conftest import database_url


def test_agent_ro_session_settings(agent_ro: psycopg.Connection) -> None:
    settings = {
        name: agent_ro.execute(f"SHOW {name}").fetchone()[0]
        for name in (
            "default_transaction_read_only",
            "statement_timeout",
            "lock_timeout",
            "idle_in_transaction_session_timeout",
        )
    }
    assert settings == {
        "default_transaction_read_only": "on",
        "statement_timeout": "5s",
        "lock_timeout": "1s",
        "idle_in_transaction_session_timeout": "10s",
    }
    (is_monitor,) = agent_ro.execute("SELECT pg_has_role('pg_monitor', 'MEMBER')").fetchone()
    assert is_monitor


def test_agent_ro_connection_limit(agent_ro: psycopg.Connection) -> None:
    """CONNECTION LIMIT 10: the fixture holds one, nine more fit, the eleventh is refused."""
    url = database_url("AGENT_RO_DATABASE_URL")
    extra = [psycopg.connect(url) for _ in range(9)]
    try:
        with pytest.raises(psycopg.OperationalError, match="too many connections"):
            psycopg.connect(url)
    finally:
        for conn in extra:
            conn.close()


PII_COLUMNS = {
    "customers": ["full_name", "email", "phone"],
    "events": ["payload"],
}
ALLOWED_COLUMNS = {
    "customers": ["id", "country", "created_at"],
    "events": ["id", "customer_id", "event_type", "processed", "created_at"],
}


def test_agent_ro_has_no_select_on_pii_columns(agent_ro: psycopg.Connection) -> None:
    def can_select(table: str, column: str) -> bool:
        (granted,) = agent_ro.execute(
            "SELECT has_column_privilege(%s, %s, 'SELECT')", (f"shop.{table}", column)
        ).fetchone()
        return granted

    for table, columns in PII_COLUMNS.items():
        for column in columns:
            assert not can_select(table, column), f"agent_ro can SELECT shop.{table}.{column}"
    for table, columns in ALLOWED_COLUMNS.items():
        for column in columns:
            assert can_select(table, column), f"agent_ro cannot SELECT shop.{table}.{column}"


def test_agent_ro_cannot_see_pii_in_pg_stats(agent_ro: psycopg.Connection) -> None:
    visible = agent_ro.execute(
        "SELECT tablename, attname FROM pg_stats WHERE schemaname = 'shop'"
    ).fetchall()
    for table, columns in PII_COLUMNS.items():
        for column in columns:
            assert (table, column) not in visible, f"pg_stats exposes shop.{table}.{column}"
    # Positive control: customers is analyzed at init, so its granted columns do show up.
    # (events is never analyzed, P3, so it has no pg_stats rows at all; the column
    # privilege test above covers it.)
    assert ("customers", "country") in visible


def test_explain_cannot_plan_queries_on_pii_columns(agent_ro: psycopg.Connection) -> None:
    agent_ro.execute("EXPLAIN SELECT id FROM shop.customers WHERE country = 'KZ'")
    for query in (
        "EXPLAIN SELECT email FROM shop.customers WHERE id = 1",
        "EXPLAIN SELECT id FROM shop.customers WHERE phone = 'x'",
        "EXPLAIN SELECT * FROM shop.customers",
        "EXPLAIN SELECT id FROM shop.events WHERE payload ? 'session'",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            agent_ro.execute(query)


def test_agent_ro_cannot_write(agent_ro: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        agent_ro.execute(
            "INSERT INTO shop.products (id, sku, name, category, price) "
            "VALUES (-1, 'x', 'x', 'x', 1)"
        )


def test_agent_ro_cannot_write_even_in_read_write_transaction(
    agent_ro: psycopg.Connection,
) -> None:
    # default_transaction_read_only is only a default: a session can override it.
    # The missing INSERT/UPDATE/DDL privileges are what actually stops the write.
    agent_ro.autocommit = False
    try:
        agent_ro.execute("SET TRANSACTION READ WRITE")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            agent_ro.execute("UPDATE shop.orders SET status = 'x' WHERE id = -1")
    finally:
        agent_ro.rollback()
    try:
        agent_ro.execute("SET TRANSACTION READ WRITE")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            agent_ro.execute("CREATE TABLE shop.agent_was_here (id int)")
    finally:
        agent_ro.rollback()


def test_agent_ro_cannot_read_telemetry(agent_ro: psycopg.Connection) -> None:
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        agent_ro.execute("SELECT 1 FROM telemetry.agent_runs LIMIT 1")


def test_telemetry_writer_can_only_insert(telemetry_writer: psycopg.Connection) -> None:
    telemetry_writer.autocommit = False
    try:
        telemetry_writer.execute(
            """
            INSERT INTO telemetry.agent_runs
                (question, status, model, prompt_version, model_turns,
                 input_tokens, output_tokens, cache_read_input_tokens,
                 cache_creation_input_tokens, latency_ms, eval_case_id)
            VALUES ('test', 'ok', 'test-model', 'v0', 1, 1, 1, 1, 1, 1, 'case')
            """
        )
    finally:
        telemetry_writer.rollback()  # leave no test rows behind

    for statement in (
        "SELECT 1 FROM telemetry.agent_runs LIMIT 1",
        "DELETE FROM telemetry.agent_runs",
        "SELECT 1 FROM shop.customers LIMIT 1",
    ):
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            telemetry_writer.execute(statement)
        telemetry_writer.rollback()


def test_analyst_cannot_log_in(agent_ro: psycopg.Connection) -> None:
    (can_login,) = agent_ro.execute(
        "SELECT rolcanlogin FROM pg_roles WHERE rolname = 'analyst'"
    ).fetchone()
    assert can_login is False
