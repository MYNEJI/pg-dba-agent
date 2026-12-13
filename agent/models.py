"""AgentResult and its parts: what one run returns to the CLI, the eval runner and telemetry."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field

Status = Literal["ok", "inconclusive", "error"]


class ToolCall(BaseModel):
    name: str
    args: dict[str, Any]
    duration_ms: int
    is_error: bool = False
    truncated: bool = False  # the tool cut its output (rows or characters)
    # What the model received, redacted and cut to TOOL_OUTPUT_KEEP_CHARS, for failure
    # analysis. Excluded from every default dump (telemetry, --json, latest.json); only the
    # eval runner's timestamped result file includes it, explicitly.
    output: str | None = Field(default=None, exclude=True)


class Usage(BaseModel):
    """Raw API usage summed over all model turns.

    `input_tokens` is UNCACHED input only, exactly as the API reports it. Cache reads and
    cache writes are counted separately and are not part of it; `total_input_tokens` adds
    the three.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    @property
    def total_input_tokens(self) -> int:
        return self.input_tokens + self.cache_read_input_tokens + self.cache_creation_input_tokens

    def add(self, usage: Any) -> None:
        """Add one API response's usage (fields may be None on some responses)."""
        self.input_tokens += usage.input_tokens or 0
        self.output_tokens += usage.output_tokens or 0
        self.cache_read_input_tokens += getattr(usage, "cache_read_input_tokens", 0) or 0
        self.cache_creation_input_tokens += getattr(usage, "cache_creation_input_tokens", 0) or 0


class AgentResult(BaseModel):
    question: str
    answer: str
    status: Status
    error: str | None = None
    stopped_by: str | None = Field(
        default=None,
        description="Why the run ended early: max_turns, run_timeout, input_token_cap, "
        "max_tokens, refusal, api_error, mcp_error, config_error, unexpected_stop_reason.",
    )
    case_id: str | None = None
    started_at: datetime | None = None
    model: str
    effort: str  # the effort sent to the API, or "default" when none was sent
    prompt_version: str
    tool_calls: list[ToolCall] = []
    model_turns: int = 0
    usage: Usage = Usage()
    latency_ms: int = 0
    cost_usd: Decimal | None = None  # None when a needed price is not configured

    @property
    def caching_note(self) -> str:
        u = self.usage
        if u.cache_read_input_tokens:
            return f"prompt cache hit: {u.cache_read_input_tokens} input tokens read from cache"
        if u.cache_creation_input_tokens:
            return (
                f"prompt cache written ({u.cache_creation_input_tokens} tokens), no cache "
                "read in this run"
            )
        if self.model_turns:
            return "prompt caching did not take effect (no cache reads or writes)"
        return "no model call was made"
