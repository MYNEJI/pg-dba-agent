"""The server as Claude Code runs it: `python -m mcp_server` over stdio."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters

from tests.conftest import database_url

REPO = Path(__file__).resolve().parent.parent
TOOLS = {
    "top_slow_queries",
    "current_locks",
    "table_stats",
    "index_usage",
    "explain_query",
    "object_privileges",
    "search_runbooks",
}


def server_env(url: str) -> dict[str, str]:
    return {**os.environ, "AGENT_RO_DATABASE_URL": url}


def run_server_until_eof(url: str) -> subprocess.CompletedProcess[bytes]:
    """Start the server with stdin already closed: it starts up, sees EOF and exits."""
    return subprocess.run(
        [sys.executable, "-m", "mcp_server"],
        cwd=REPO,
        env=server_env(url),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        timeout=60,
    )


def test_stdout_carries_nothing_but_protocol() -> None:
    result = run_server_until_eof(database_url("AGENT_RO_DATABASE_URL"))
    assert result.stdout == b"", "logs or prints leaked onto the protocol stream"
    assert b"connected as agent_ro" in result.stderr


def test_server_refuses_to_start_as_other_role() -> None:
    result = run_server_until_eof(database_url("APP_DATABASE_URL"))
    assert result.returncode == 2
    assert result.stdout == b""
    assert b"must connect as agent_ro, not app_user" in result.stderr


def test_tools_over_stdio() -> None:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcp_server"],
        env={"AGENT_RO_DATABASE_URL": database_url("AGENT_RO_DATABASE_URL")},
        cwd=REPO,
    )

    async def session() -> None:
        async with Client(params) as client:
            tools = (await client.list_tools()).tools
            assert {t.name for t in tools} == TOOLS
            assert all(t.annotations and t.annotations.read_only_hint for t in tools)

            result = await client.call_tool("index_usage", {"schema": "shop"})
            assert not result.is_error
            groups = result.structured_content["duplicate_indexes"]
            assert [g["table"] for g in groups] == ["products"]

            rejected = await client.call_tool("explain_query", {"sql": "DELETE FROM shop.orders"})
            assert rejected.is_error
            assert "query rejected" in rejected.content[0].text

    anyio.run(session)
