"""The MCP side of the agent: start `python -m mcp_server` over stdio as a child process,
list its tools as Anthropic tool definitions, and call them.

The child gets a minimal environment: the MCP SDK's safe defaults (PATH, HOME, ...) plus
AGENT_RO_DATABASE_URL and MCP_* settings. It never sees ANTHROPIC_API_KEY or any other
secret of the agent process.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from mcp import Client, StdioServerParameters

from agent.models import ToolCall
from agent.redact import redact

# Characters of each tool output kept on ToolCall.output (eval failure analysis only).
TOOL_OUTPUT_KEEP_CHARS = 1500

REPO = Path(__file__).resolve().parent.parent


def server_params(agent_ro_url: str, env: Mapping[str, str] | None = None) -> StdioServerParameters:
    env = os.environ if env is None else env
    child_env = {k: v for k, v in env.items() if k.startswith("MCP_")}
    child_env["AGENT_RO_DATABASE_URL"] = agent_ro_url
    return StdioServerParameters(
        command=sys.executable, args=["-m", "mcp_server"], env=child_env, cwd=REPO
    )


class McpTools:
    """One MCP session for one agent run."""

    def __init__(self, client: Client) -> None:
        self._client = client
        self.definitions: list[dict[str, Any]] = []

    async def load(self) -> None:
        tools = (await self._client.list_tools()).tools
        # Deterministic order: the tool list is part of the cached prompt prefix.
        self.definitions = [
            {"name": t.name, "description": t.description or "", "input_schema": t.input_schema}
            for t in sorted(tools, key=lambda t: t.name)
        ]

    async def call(self, name: str, args: dict[str, Any]) -> tuple[str, ToolCall]:
        """Run one tool. Errors become an error result for the model, never an exception."""
        started = time.monotonic()
        truncated = False
        if name not in {d["name"] for d in self.definitions}:
            text, is_error = f"unknown tool {name!r}", True
        else:
            try:
                result = await self._client.call_tool(name, args)
                text = "\n".join(c.text for c in result.content if getattr(c, "text", None))
                is_error = bool(result.is_error)
                structured = result.structured_content or {}
                truncated = bool(structured.get("truncated"))
            except Exception as exc:  # the session itself failed: report, do not crash
                text, is_error = f"tool call failed: {type(exc).__name__}: {exc}", True
        text = text or "(empty result)"
        call = ToolCall(
            name=name,
            args=args,
            duration_ms=round((time.monotonic() - started) * 1000),
            is_error=is_error,
            truncated=truncated,
            # Redact first, then cut, so a key is never left half-visible at the cut.
            output=redact(text)[:TOOL_OUTPUT_KEEP_CHARS],
        )
        return text, call


@asynccontextmanager
async def mcp_session(agent_ro_url: str) -> AsyncIterator[McpTools]:
    async with Client(server_params(agent_ro_url)) as client:
        tools = McpTools(client)
        await tools.load()
        yield tools
