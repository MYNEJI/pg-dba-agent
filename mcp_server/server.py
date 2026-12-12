"""The MCP server: read-only PostgreSQL diagnostics for a DBA assistant, over stdio."""

from __future__ import annotations

import logging

from mcp.server.mcpserver import MCPServer
from mcp.types import ToolAnnotations

from mcp_server.db import EXPECTED_ROLE, check_role, connection
from mcp_server.tools.explain import (
    RestrictedTable,
    build_description,
    load_restricted_tables,
    make_explain_query,
)
from mcp_server.tools.privileges import object_privileges
from mcp_server.tools.runbooks import search_runbooks
from mcp_server.tools.stats import current_locks, index_usage, table_stats, top_slow_queries

log = logging.getLogger("mcp_server")

INSTRUCTIONS = """Read-only diagnostics for a PostgreSQL database. Every tool runs a fixed \
query against system catalogs and statistics views; nothing can change the database, and \
no tool accepts arbitrary SQL except explain_query, which only plans one SELECT. Gather \
evidence with the tools, then use search_runbooks for the recommended fix. Recommend fix \
SQL for a human to run manually after review; never claim it was executed."""

READ_ONLY = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)


def startup_check() -> list[RestrictedTable]:
    """Connect once: refuse to start unless the role is agent_ro, and read the column
    restrictions that go into explain_query's description."""
    with connection() as conn:
        check_role(conn)
        restricted = load_restricted_tables(conn)
    log.info(
        "connected as %s; restricted tables: %s",
        EXPECTED_ROLE,
        ", ".join(t.name for t in restricted) or "none",
    )
    return restricted


def build_server(restricted: list[RestrictedTable]) -> MCPServer:
    server = MCPServer(name="pg-dba", instructions=INSTRUCTIONS)
    for tool in (top_slow_queries, current_locks, table_stats, index_usage):
        server.add_tool(tool, annotations=READ_ONLY)
    server.add_tool(
        make_explain_query(restricted),
        name="explain_query",
        description=build_description(restricted),
        annotations=READ_ONLY,
    )
    server.add_tool(object_privileges, annotations=READ_ONLY)
    server.add_tool(search_runbooks, annotations=READ_ONLY)
    return server
