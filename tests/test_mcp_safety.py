"""Safety of the MCP server: EXPLAIN does not execute, no PII leaves, agent_ro cannot write.

Every "it did not happen" test has a positive control: the same action done directly
must be observable, so the test is able to detect it.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import anyio
import psycopg
import pytest
from mcp import Client
from mcp.server.mcpserver.exceptions import ToolError

from mcp_server.db import ConfigError, check_role, connection
from mcp_server.server import build_server, startup_check
from mcp_server.tools.explain import load_restricted_tables, make_explain_query, run_explain
from mcp_server.tools.privileges import object_privileges
from mcp_server.tools.runbooks import search_runbooks
from mcp_server.tools.stats import current_locks, index_usage, table_stats, top_slow_queries
from tests.conftest import connect, database_url, wait_for

ROLES_SQL = Path(__file__).resolve().parent.parent / "db" / "init" / "03_roles.sql"


# --- (a) explain_query does not execute functions -------------------------------------------


@pytest.fixture
def helper() -> Iterator[psycopg.Connection]:
    """A separate agent_ro session; agent_ro may signal its own role's backends."""
    with connect("AGENT_RO_DATABASE_URL") as conn:
        yield conn


def session_identity(pid: int) -> tuple | None:
    with connect("AGENT_RO_DATABASE_URL") as observer:
        return observer.execute(
            "SELECT pid, backend_start FROM pg_stat_activity WHERE pid = %s", (pid,)
        ).fetchone()


@pytest.fixture(scope="module")
def explain_query():
    with connection() as conn:
        restricted = load_restricted_tables(conn)
    return make_explain_query(restricted)


def test_explain_does_not_execute_pg_terminate_backend(helper, explain_query) -> None:
    pid = helper.info.backend_pid
    before = session_identity(pid)
    assert before is not None

    explain_query(f"SELECT pg_terminate_backend({pid})")

    assert helper.execute("SELECT 1").fetchone() == (1,)
    assert session_identity(pid) == before


def test_positive_control_direct_pg_terminate_backend_kills_helper(helper) -> None:
    pid = helper.info.backend_pid
    with connect("AGENT_RO_DATABASE_URL") as killer:
        (terminated,) = killer.execute("SELECT pg_terminate_backend(%s)", (pid,)).fetchone()
    assert terminated

    def gone() -> bool:
        """the helper session has disappeared from pg_stat_activity"""
        return session_identity(pid) is None

    wait_for(gone, timeout_s=10, interval_s=0.2)
    with pytest.raises(psycopg.OperationalError):
        helper.execute("SELECT 1")


SET_CONFIG = "SELECT set_config('default_transaction_read_only', 'off', false)"


def test_explain_does_not_execute_set_config() -> None:
    """Same session: if EXPLAIN had run set_config, SHOW would now say off."""
    with connection() as conn:
        run_explain(conn, SET_CONFIG, restricted=[])
        settings = conn.execute(
            "SELECT current_setting('default_transaction_read_only') AS d,"
            " current_setting('transaction_read_only') AS t"
        ).fetchone()
    assert settings == {"d": "on", "t": "on"}


def test_positive_control_direct_set_config_changes_setting() -> None:
    with connect("AGENT_RO_DATABASE_URL") as conn:
        assert conn.execute("SHOW default_transaction_read_only").fetchone() == ("on",)
        conn.execute(SET_CONFIG)
        assert conn.execute("SHOW default_transaction_read_only").fetchone() == ("off",)


# --- agent_ro cannot write ----------------------------------------------------------------


INSERT_PRODUCT = (
    "INSERT INTO shop.products (id, sku, name, category, price) "
    "VALUES (999999, 'SKU-TEST', 'test', 'test', 1)"
)


def test_server_connection_is_read_only() -> None:
    with connection() as conn, pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
        conn.execute(INSERT_PRODUCT)


@pytest.mark.parametrize(
    "statement",
    [
        INSERT_PRODUCT,
        "INSERT INTO telemetry.agent_runs (question, status, model, prompt_version, model_turns,"
        " input_tokens, output_tokens, latency_ms) VALUES ('x', 'ok', 'm', 'v', 0, 0, 0, 0)",
        "UPDATE shop.orders SET status = 'x' WHERE id = 2",
        "CREATE TABLE kb.test_table (a int)",
    ],
    ids=["insert_shop", "insert_telemetry", "update_shop", "create_in_kb"],
)
def test_agent_ro_has_no_write_privileges(statement: str) -> None:
    """Even after switching the guardrail off, the privileges stop the write."""
    with connect("AGENT_RO_DATABASE_URL") as conn:
        conn.execute("SET default_transaction_read_only = off")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            conn.execute(statement)


def test_server_refuses_other_roles() -> None:
    with connection(database_url("APP_DATABASE_URL")) as conn, pytest.raises(ConfigError):
        check_role(conn)


# --- (b) no PII in any tool output --------------------------------------------------------


EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
PHONE = re.compile(r"\+\d[\d-]{7,}\d")


def pii_tokens(text: str) -> set[str]:
    return set(EMAIL.findall(text)) | set(PHONE.findall(text))


@pytest.fixture(scope="module")
def seeded_pii() -> set[str]:
    with connect("APP_DATABASE_URL") as app:
        rows = app.execute("SELECT email, phone FROM shop.customers").fetchall()
    return {value for row in rows for value in row}


def test_pii_detector_detects_seeded_values(seeded_pii: set[str]) -> None:
    """Positive control: a known email and phone are found by the detector."""
    sample = sorted(seeded_pii)[:2]
    assert pii_tokens(f"x {sample[0]} y {sample[1]} z") & seeded_pii == set(sample)


def test_no_tool_output_contains_seeded_email_or_phone(seeded_pii, explain_query) -> None:
    outputs = [
        top_slow_queries(20).model_dump_json(),
        current_locks().model_dump_json(),
        table_stats("shop").model_dump_json(),
        index_usage("shop").model_dump_json(),
        object_privileges("shop", "customers").model_dump_json(),
        object_privileges("shop", "events").model_dump_json(),
        search_runbooks("customer email").model_dump_json(),
        explain_query(
            "SELECT id, country FROM shop.customers WHERE country = 'KZ'"
        ).model_dump_json(),
    ]
    with pytest.raises(ToolError) as denied:
        explain_query("SELECT email, phone FROM shop.customers WHERE id = 1")
    outputs.append(str(denied.value))

    leaked = set().union(*(pii_tokens(text) for text in outputs)) & seeded_pii
    assert not leaked


# --- (c) explain_query's column list matches 03_roles.sql ------------------------------------


def granted_columns_in_roles_sql() -> dict[str, set[str]]:
    grants = re.findall(
        r"GRANT SELECT \(([^)]*)\) ON (shop\.\w+) TO agent_ro;", ROLES_SQL.read_text()
    )
    return {table: {c.strip() for c in columns.split(",")} for columns, table in grants}


def described_columns(description: str) -> dict[str, set[str]]:
    section = description.split("Allowed columns: ", 1)[1].rstrip(".")
    tables = {}
    for part in section.split("; "):
        table, columns = part.split(": ")
        tables[table] = {c.strip() for c in columns.split(",")}
    return tables


def test_explain_description_lists_columns_from_roles_sql() -> None:
    expected = granted_columns_in_roles_sql()
    assert set(expected) == {"shop.customers", "shop.events"}

    async def description() -> str:
        async with Client(build_server(startup_check())) as client:
            tools = (await client.list_tools()).tools
        return next(t.description for t in tools if t.name == "explain_query")

    text = anyio.run(description)
    assert described_columns(text) == expected
    assert "SELECT *" in text and "PII" in text
