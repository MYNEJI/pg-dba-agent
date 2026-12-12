"""Connections to Postgres as agent_ro, with per-session guardrails.

Every tool call opens one short-lived connection and closes it at the end. A semaphore
caps the server at MAX_CONNECTIONS concurrent connections (agent_ro has CONNECTION LIMIT 10,
shared with tests and other clients).

The guarantee that nothing is written is agent_ro's privileges (no write privileges
anywhere). The session settings below are guardrails against mistakes in our own tools:
every transaction is read-only and every statement has a timeout.
"""

from __future__ import annotations

import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager

import psycopg
from mcp.server.mcpserver.exceptions import ToolError
from psycopg.rows import dict_row

EXPECTED_ROLE = "agent_ro"
MAX_CONNECTIONS = 2
APPLICATION_NAME = "pg-dba-mcp"

# Sent as libpq `options`, so they apply from the first statement of the session.
SESSION_SETTINGS = {
    "default_transaction_read_only": "on",
    "statement_timeout": "5s",
    "lock_timeout": "1s",
    "idle_in_transaction_session_timeout": "10s",
}

_slots = threading.BoundedSemaphore(MAX_CONNECTIONS)


class ConfigError(RuntimeError):
    """The server is not configured to run safely; it refuses to start."""


def database_url() -> str:
    url = os.environ.get("AGENT_RO_DATABASE_URL")
    if not url:
        raise ConfigError("AGENT_RO_DATABASE_URL is not set (see .env.example)")
    return url


def session_options() -> str:
    return " ".join(f"-c {name}={value}" for name, value in SESSION_SETTINGS.items())


@contextmanager
def connection(url: str | None = None) -> Iterator[psycopg.Connection]:
    """A read-only connection for one tool call. Nothing is ever committed."""
    with _slots:
        conn = psycopg.connect(
            url or database_url(),
            options=session_options(),
            application_name=APPLICATION_NAME,
            connect_timeout=5,
            row_factory=dict_row,
        )
        try:
            # psycopg opens every transaction with BEGIN READ ONLY.
            conn.read_only = True
            yield conn
        finally:
            conn.close()  # the open transaction, if any, is rolled back


def short_error(exc: psycopg.Error) -> str:
    """The primary Postgres message only: no query text, no detail lines."""
    message = exc.diag.message_primary if exc.diag else None
    return message or type(exc).__name__


@contextmanager
def tool_connection() -> Iterator[psycopg.Connection]:
    """connection() for a tool: database errors reach the model as a short ToolError
    (otherwise the MCP SDK replaces them with a generic message)."""
    try:
        with connection() as conn:
            yield conn
    except psycopg.Error as exc:
        raise ToolError(f"database error: {short_error(exc)}") from exc


def check_role(conn: psycopg.Connection) -> None:
    """Refuse to serve unless connected as agent_ro, and agent_ro is not a superuser."""
    row = conn.execute(
        "SELECT current_user AS role, rolsuper FROM pg_roles WHERE rolname = current_user"
    ).fetchone()
    if row is None or row["role"] != EXPECTED_ROLE:
        role = row["role"] if row else "unknown"
        raise ConfigError(f"the MCP server must connect as {EXPECTED_ROLE}, not {role}")
    if row["rolsuper"]:
        raise ConfigError(f"{EXPECTED_ROLE} must not be a superuser")
