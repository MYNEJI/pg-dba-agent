"""run_agent: the tool-calling loop. Used by the CLI and by the eval runner.

One run = one MCP session (child process) + up to `max_turns` model calls. Every way a run
can end produces an AgentResult with a status; nothing raises to the caller:

- ok            the model gave a final answer (stop_reason end_turn / stop_sequence)
- inconclusive  a limit stopped the investigation: max turns, wall-clock time, input tokens
- error         API failure, MCP failure, bad config, max_tokens (the answer would be
                truncated), a model refusal, or an unexpected stop reason
"""

from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Protocol

import anthropic
import anyio

from agent.config import ConfigError, Settings, load_settings
from agent.cost import run_cost
from agent.mcp_tools import McpTools, mcp_session
from agent.models import AgentResult, Status, ToolCall, Usage
from agent.prompts import DEFAULT_PROMPT_VERSION, PROMPTS
from agent.redact import first_line, redact
from agent.telemetry import log_run

logger = logging.getLogger(__name__)


class MessagesClient(Protocol):
    """What the loop needs from anthropic.AsyncAnthropic (a fake in tests)."""

    @property
    def messages(self) -> Any: ...


@dataclass(frozen=True)
class Outcome:
    status: Status
    answer: str = ""
    stopped_by: str | None = None
    error: str | None = None


class _Stop(Exception):  # noqa: N818 - internal control flow inside _Run only
    def __init__(self, status: Status, stopped_by: str, message: str) -> None:
        super().__init__(message)
        self.outcome = Outcome(status=status, stopped_by=stopped_by, error=message)


def _text_of(content: list[Any]) -> str:
    return "\n\n".join(b.text for b in content if getattr(b, "type", None) == "text").strip()


def _api_error_message(exc: anthropic.APIError) -> str:
    # Most specific first. Messages carry the server's error text, never request headers.
    if isinstance(exc, anthropic.APITimeoutError):
        return "Anthropic API request timed out (ANTHROPIC_TIMEOUT_S) after all retries"
    if isinstance(exc, anthropic.APIConnectionError):
        return "could not connect to the Anthropic API"
    if isinstance(exc, anthropic.AuthenticationError):
        return "the Anthropic API rejected the credentials (HTTP 401): check ANTHROPIC_API_KEY"
    if isinstance(exc, anthropic.APIStatusError):
        return f"Anthropic API error HTTP {exc.status_code} ({type(exc).__name__}): {exc.message}"
    return f"Anthropic API error ({type(exc).__name__})"


class _Run:
    def __init__(self, settings: Settings, client: MessagesClient, question: str) -> None:
        self.settings = settings
        self.client = client
        self.question = question
        self.usage = Usage()
        self.tool_calls: list[ToolCall] = []
        self.turns = 0
        self.last_text = ""

    def _request(self, tools: McpTools, messages: list[dict[str, Any]]) -> dict[str, Any]:
        s = self.settings
        request: dict[str, Any] = {
            "model": s.model,
            "max_tokens": s.max_output_tokens,
            # Cached prefix shared by all runs: tool definitions + this system block.
            "system": [
                {
                    "type": "text",
                    "text": PROMPTS[s.prompt_version],
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "tools": tools.definitions,
            "messages": messages,
            # Automatic caching of the conversation as it grows within this run.
            "cache_control": {"type": "ephemeral"},
        }
        if s.effort:
            request["output_config"] = {"effort": s.effort}
        return request

    async def investigate(self, tools: McpTools) -> Outcome:
        try:
            return Outcome(status="ok", answer=await self._loop(tools))
        except _Stop as stop:
            return stop.outcome

    async def _loop(self, tools: McpTools) -> str:
        s = self.settings
        messages: list[dict[str, Any]] = [{"role": "user", "content": self.question}]
        while True:
            if self.turns >= s.max_turns:
                raise _Stop(
                    "inconclusive",
                    "max_turns",
                    f"stopped after {s.max_turns} model turns (AGENT_MAX_TURNS) "
                    "without a final answer",
                )
            if self.usage.total_input_tokens >= s.max_input_tokens:
                raise _Stop(
                    "inconclusive",
                    "input_token_cap",
                    f"stopped after {self.usage.total_input_tokens} input tokens; the cap "
                    f"is {s.max_input_tokens} (AGENT_MAX_INPUT_TOKENS)",
                )
            try:
                response = await self.client.messages.create(**self._request(tools, messages))
            except anthropic.APIError as exc:
                raise _Stop("error", "api_error", _api_error_message(exc)) from exc
            self.turns += 1
            self.usage.add(response.usage)
            text = _text_of(response.content)
            self.last_text = text or self.last_text

            match response.stop_reason:
                case "end_turn" | "stop_sequence":
                    if not text:
                        raise _Stop("inconclusive", "empty_answer", "the model gave no answer")
                    return text
                case "tool_use":
                    # The whole response goes back unchanged, thinking blocks included.
                    messages.append({"role": "assistant", "content": response.content})
                    results = await self._run_tools(tools, response.content)
                    messages.append({"role": "user", "content": results})
                case "max_tokens":
                    raise _Stop(
                        "error",
                        "max_tokens",
                        f"the model's output hit max_tokens ({s.max_output_tokens}, "
                        "AGENT_MAX_OUTPUT_TOKENS); the answer would be truncated, so it is "
                        "not shown",
                    )
                case "refusal":
                    details = getattr(response, "stop_details", None)
                    category = getattr(details, "category", None) or "unspecified"
                    raise _Stop(
                        "error",
                        "refusal",
                        f"the model declined to answer (refusal, category: {category})",
                    )
                case other:
                    raise _Stop(
                        "error",
                        "unexpected_stop_reason",
                        f"unexpected stop_reason {other!r} from the API",
                    )

    async def _run_tools(self, tools: McpTools, content: list[Any]) -> list[dict[str, Any]]:
        """Run every tool_use block of one turn; all results go back in one user message."""
        results = []
        for block in content:
            if getattr(block, "type", None) != "tool_use":
                continue
            args = block.input if isinstance(block.input, dict) else {}
            text, call = await tools.call(block.name, args)
            self.tool_calls.append(call)
            result: dict[str, Any] = {
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": text,
            }
            if call.is_error:
                result["is_error"] = True
            results.append(result)
        return results


def _final_answer(outcome: Outcome, last_text: str) -> str:
    if outcome.status == "ok":
        return outcome.answer
    if outcome.status == "inconclusive":
        answer = f"The investigation was inconclusive: {outcome.error}."
        if last_text:
            answer += f"\n\nNotes so far (incomplete):\n{last_text}"
        return answer
    return f"The run failed: {outcome.error}."


async def _investigate(settings: Settings, run: _Run) -> Outcome:
    """One MCP session and the model loop, under the run's wall-clock limit."""
    outcome: Outcome | None = None
    try:
        with anyio.fail_after(settings.run_timeout_s):
            try:
                async with mcp_session(settings.agent_ro_url) as tools:
                    outcome = await run.investigate(tools)
            except Exception as exc:  # MCP server did not start, or the session broke
                if outcome is None:
                    outcome = Outcome(
                        "error",
                        stopped_by="mcp_error",
                        error=f"MCP server error: {first_line(exc)}",
                    )
    except TimeoutError:
        outcome = Outcome(
            "inconclusive",
            stopped_by="run_timeout",
            error=f"stopped after {settings.run_timeout_s:g} s, the run time limit "
            "(AGENT_RUN_TIMEOUT_S)",
        )
    assert outcome is not None
    return outcome


async def _close_client(client: anthropic.AsyncAnthropic) -> None:
    """Close the HTTP connections while the event loop is still running. A failure here
    must not change the run's result."""
    try:
        await client.close()
    except Exception as exc:  # pragma: no cover - defensive
        logger.debug("closing the Anthropic client failed: %s", first_line(exc))


async def arun_agent(
    question: str,
    *,
    case_id: str | None = None,
    client: MessagesClient | None = None,
    settings: Settings | None = None,
    prompt_version: str | None = None,
    log: bool = True,
) -> AgentResult:
    started = time.monotonic()
    started_at = datetime.now(UTC)
    try:
        settings = settings or load_settings()
        if prompt_version is not None:
            # Explicit choice (the eval runner) wins over AGENT_PROMPT_VERSION.
            # model_copy skips validators, so check here.
            if prompt_version not in PROMPTS:
                raise ConfigError(f"unknown prompt version {prompt_version!r}")
            settings = settings.model_copy(update={"prompt_version": prompt_version})
    except ConfigError as exc:
        result = AgentResult(
            question=question,
            answer=f"The run failed: configuration error: {exc}.",
            status="error",
            error=str(exc),
            stopped_by="config_error",
            case_id=case_id,
            started_at=started_at,
            model=os.environ.get("ANTHROPIC_MODEL", "").strip() or "unset",
            effort=os.environ.get("ANTHROPIC_EFFORT", "").strip() or "default",
            # No model call was made; record what was asked for.
            prompt_version=prompt_version
            or os.environ.get("AGENT_PROMPT_VERSION", "").strip()
            or DEFAULT_PROMPT_VERSION,
        )
        if log:
            log_run(result, os.environ.get("TELEMETRY_DATABASE_URL"))
        return result

    owned: anthropic.AsyncAnthropic | None = None
    if client is None:
        # Created here, so closed here (below); a client passed in belongs to the caller.
        client = owned = anthropic.AsyncAnthropic(
            timeout=settings.request_timeout_s, max_retries=settings.max_retries
        )
    run = _Run(settings, client, question)
    try:
        outcome = await _investigate(settings, run)
    finally:
        if owned is not None:
            await _close_client(owned)

    result = AgentResult(
        question=question,
        answer=redact(_final_answer(outcome, run.last_text)),
        status=outcome.status,
        error=redact(outcome.error) if outcome.error else None,
        stopped_by=outcome.stopped_by,
        case_id=case_id,
        started_at=started_at,
        model=settings.model,
        effort=settings.effort_label,
        prompt_version=settings.prompt_version,
        tool_calls=run.tool_calls,
        model_turns=run.turns,
        usage=run.usage,
        latency_ms=round((time.monotonic() - started) * 1000),
        cost_usd=run_cost(run.usage, settings.prices),
    )
    if log:
        log_run(result, settings.telemetry_url)
    return result


def run_agent(
    question: str,
    *,
    case_id: str | None = None,
    client: MessagesClient | None = None,
    settings: Settings | None = None,
    prompt_version: str | None = None,
    log: bool = True,
) -> AgentResult:
    """Answer one question. Never raises for API, MCP or limit problems: see `status`.

    `prompt_version` (a key of agent.prompts.PROMPTS) overrides the configured version
    without touching the environment; the version used is recorded in the result.
    """

    async def main() -> AgentResult:
        return await arun_agent(
            question,
            case_id=case_id,
            client=client,
            settings=settings,
            prompt_version=prompt_version,
            log=log,
        )

    return anyio.run(main)
