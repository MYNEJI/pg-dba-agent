"""Fake Anthropic client and settings for agent and eval tests (no network). The MCP server
and database are real: tests run against the seeded compose database.
"""

from __future__ import annotations

import copy
from decimal import Decimal
from typing import Any

from anthropic.types import Message

from agent.config import Prices, Settings
from tests.conftest import database_url

# --- Fake Anthropic client -------------------------------------------------------------------


def text(t: str) -> dict[str, Any]:
    return {"type": "text", "text": t}


def tool(tool_id: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": args}


def message(
    stop_reason: str, *blocks: dict[str, Any], input_tokens: int = 100, **extra: Any
) -> Message:
    return Message.model_validate(
        {
            "id": "msg_fake",
            "type": "message",
            "role": "assistant",
            "model": "fake-model",
            "content": list(blocks),
            "stop_reason": stop_reason,
            "stop_sequence": None,
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": 20,
                "cache_read_input_tokens": 50,
                "cache_creation_input_tokens": 10,
            },
            **extra,
        }
    )


class FakeMessages:
    def __init__(
        self, script: list[Message | BaseException] | None, repeat: Message | None
    ) -> None:
        self.script = list(script or [])
        self.repeat = repeat
        self.requests: list[dict[str, Any]] = []

    async def create(self, **kwargs: Any) -> Message:
        self.requests.append(copy.deepcopy(kwargs))
        if self.script:
            item = self.script.pop(0)
        elif self.repeat is not None:
            item = self.repeat
        else:
            raise AssertionError("fake client: no more scripted responses")
        if isinstance(item, BaseException):
            raise item
        return item


class FakeClient:
    def __init__(self, *script: Message | BaseException, repeat: Message | None = None) -> None:
        self.messages = FakeMessages(list(script), repeat)

    @property
    def requests(self) -> list[dict[str, Any]]:
        return self.messages.requests


def settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "model": "fake-model",
        "agent_ro_url": database_url("AGENT_RO_DATABASE_URL"),
        "telemetry_url": database_url("TELEMETRY_DATABASE_URL"),
        "prices": Prices(input=Decimal(1), output=Decimal(5)),
    }
    return Settings(**(values | overrides))


def tool_results(request: dict[str, Any]) -> list[dict[str, Any]]:
    """The tool_result blocks in the last user message of a request."""
    last = request["messages"][-1]
    assert last["role"] == "user"
    return last["content"]
