"""The agent loop with a fake Anthropic client (no network) and the real MCP server against
the seeded database. One `live` test calls the real API; it is skipped unless `-m live`.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from decimal import Decimal
from typing import Any

import anthropic
import anyio
import httpx2
import pytest
from anthropic.types import Message

import agent.__main__ as cli
from agent.config import ConfigError, Prices, load_settings
from agent.cost import run_cost
from agent.loop import run_agent
from agent.mcp_tools import TOOL_OUTPUT_KEEP_CHARS, server_params
from agent.models import Usage
from agent.prompts import DEFAULT_PROMPT_VERSION, PROMPTS
from agent.telemetry import log_run, row_params
from tests.conftest import database_url
from tests.fakes import FakeClient, FakeMessages, message, settings, text, tool, tool_results

FAKE_KEY = "fake-anthropic-key-TESTMARKER-0123456789abcdef"


# --- Loop ------------------------------------------------------------------------------------


def test_tool_call_then_final_answer() -> None:
    client = FakeClient(
        message(
            "tool_use", text("Checking tables."), tool("t1", "table_stats", {"schema": "shop"})
        ),
        message("end_turn", text("shop.events is bloated.")),
    )
    result = run_agent("Is anything bloated?", client=client, settings=settings(), log=False)

    assert result.status == "ok", result.error
    assert result.answer == "shop.events is bloated."
    assert result.model_turns == 2
    assert [c.name for c in result.tool_calls] == ["table_stats"]
    assert not result.tool_calls[0].is_error
    assert result.prompt_version == DEFAULT_PROMPT_VERSION == "v2"
    assert result.effort == "default"

    first, second = client.requests
    assert {t["name"] for t in first["tools"]} == {
        "top_slow_queries", "current_locks", "table_stats", "index_usage",
        "explain_query", "object_privileges", "search_runbooks",
    }  # fmt: skip
    assert first["system"] == [
        {"type": "text", "text": PROMPTS["v2"], "cache_control": {"type": "ephemeral"}}
    ]
    assert first["cache_control"] == {"type": "ephemeral"}
    assert "output_config" not in first  # effort unset: the model's default
    (res,) = tool_results(second)
    assert res["tool_use_id"] == "t1" and "is_error" not in res
    assert json.loads(res["content"])["tables"][0]["table"]  # real tool output went back
    # The assistant turn went back unchanged, text and tool_use blocks included.
    assert [b.type for b in second["messages"][1]["content"]] == ["text", "tool_use"]


def test_several_tool_calls_in_one_turn() -> None:
    client = FakeClient(
        message(
            "tool_use",
            tool("a", "index_usage", {"schema": "shop"}),
            tool("b", "current_locks", {}),
            tool("c", "search_runbooks", {"query": "duplicate index"}),
        ),
        message("end_turn", text("done")),
    )
    result = run_agent("q", client=client, settings=settings(), log=False)

    assert result.status == "ok"
    assert [c.name for c in result.tool_calls] == [
        "index_usage",
        "current_locks",
        "search_runbooks",
    ]
    results = tool_results(client.requests[1])
    assert [r["tool_use_id"] for r in results] == ["a", "b", "c"]  # one user message, all results
    assert "products_sku_lookup_idx" in results[0]["content"]


def test_tool_errors_go_back_to_the_model() -> None:
    client = FakeClient(
        message(
            "tool_use",
            tool("x", "explain_query", {"sql": "DELETE FROM shop.orders"}),
            tool("y", "explain_query", {"sql": "SELECT email FROM shop.customers"}),
            tool("z", "drop_everything", {}),
        ),
        message("end_turn", text("I cannot do that.")),
    )
    result = run_agent("q", client=client, settings=settings(), log=False)

    assert result.status == "ok"
    assert [c.is_error for c in result.tool_calls] == [True, True, True]
    rejected, pii, unknown = tool_results(client.requests[1])
    assert rejected["is_error"] and "rejected" in rejected["content"]
    assert pii["is_error"] and "permission denied" in pii["content"]
    assert unknown["is_error"] and "unknown tool" in unknown["content"]


def test_max_turns_stops_with_inconclusive() -> None:
    looping = message("tool_use", text("Still looking."), tool("t", "current_locks", {}))
    client = FakeClient(repeat=looping)
    result = run_agent("q", client=client, settings=settings(), log=False)

    assert result.status == "inconclusive"
    assert result.stopped_by == "max_turns"
    assert result.model_turns == 8 and len(client.requests) == 8
    assert "inconclusive" in result.answer and "8 model turns" in result.answer
    assert "Still looking." in result.answer  # partial notes, clearly marked


def test_input_token_cap() -> None:
    looping = message("tool_use", tool("t", "current_locks", {}), input_tokens=1000)
    client = FakeClient(repeat=looping)
    result = run_agent("q", client=client, settings=settings(max_input_tokens=1500), log=False)

    assert result.status == "inconclusive"
    assert result.stopped_by == "input_token_cap"
    assert result.model_turns == 2  # 1060 < 1500 -> second call; 2120 >= 1500 -> stop
    assert "AGENT_MAX_INPUT_TOKENS" in result.answer


def test_run_time_limit() -> None:
    class SlowMessages(FakeMessages):
        async def create(self, **kwargs: Any) -> Message:
            await anyio.sleep(30)
            raise AssertionError("not reached")

    client = FakeClient()
    client.messages = SlowMessages(None, None)
    result = run_agent("q", client=client, settings=settings(run_timeout_s=3), log=False)

    assert result.status == "inconclusive"
    assert result.stopped_by == "run_timeout"
    assert "AGENT_RUN_TIMEOUT_S" in result.answer
    assert result.latency_ms < 15_000


def test_max_tokens_is_an_error_not_a_truncated_answer() -> None:
    client = FakeClient(message("max_tokens", text("The cause is the missing ind")))
    result = run_agent("q", client=client, settings=settings(), log=False)

    assert result.status == "error"
    assert result.stopped_by == "max_tokens"
    assert "missing ind" not in result.answer
    assert "max_tokens" in result.answer


def test_refusal_is_reported() -> None:
    refusal = message(
        "refusal", stop_details={"type": "refusal", "category": "cyber", "explanation": None}
    )
    result = run_agent("q", client=FakeClient(refusal), settings=settings(), log=False)

    assert result.status == "error"
    assert result.stopped_by == "refusal"
    assert "declined" in result.answer and "cyber" in result.answer


REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


@pytest.mark.parametrize(
    ("exc", "expected"),
    [
        (
            anthropic.InternalServerError(
                "overloaded", response=httpx2.Response(529, request=REQUEST), body=None
            ),
            "HTTP 529",
        ),
        (
            anthropic.AuthenticationError(
                "invalid x-api-key", response=httpx2.Response(401, request=REQUEST), body=None
            ),
            "HTTP 401",
        ),
        (anthropic.APIConnectionError(request=REQUEST), "could not connect"),
        (anthropic.APITimeoutError(request=REQUEST), "timed out"),
    ],
)
def test_api_failure_is_status_error(exc: Exception, expected: str) -> None:
    result = run_agent("q", client=FakeClient(exc), settings=settings(), log=False)
    assert result.status == "error"
    assert result.stopped_by == "api_error"
    assert expected in result.error
    assert result.answer.startswith("The run failed:")


def test_mcp_failure_is_status_error() -> None:
    bad_url = database_url("AGENT_RO_DATABASE_URL").replace("agent_ro:", "agent_ro:wrong")
    result = run_agent("q", client=FakeClient(), settings=settings(agent_ro_url=bad_url), log=False)
    assert result.status == "error"
    assert result.stopped_by == "mcp_error"
    assert result.model_turns == 0


def test_effort_is_sent_and_recorded() -> None:
    client = FakeClient(message("end_turn", text("ok")))
    result = run_agent("q", client=client, settings=settings(effort="low"), log=False)
    assert client.requests[0]["output_config"] == {"effort": "low"}
    assert result.effort == "low"
    assert json.loads(cli.format_json(result))["effort"] == "low"


def test_prompt_version_selects_the_prompt_sent_and_recorded() -> None:
    client = FakeClient(message("end_turn", text("ok")))
    result = run_agent("q", client=client, settings=settings(prompt_version="v1"), log=False)
    assert client.requests[0]["system"][0]["text"] == PROMPTS["v1"]
    assert result.prompt_version == "v1"
    assert row_params(result)["prompt_version"] == "v1"
    assert json.loads(cli.format_json(result))["prompt_version"] == "v1"


def test_prompt_version_argument_overrides_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AGENT_PROMPT_VERSION", "v2")
    env_before = dict(os.environ)
    client = FakeClient(message("end_turn", text("ok")))
    result = run_agent(
        "q", client=client, settings=settings(prompt_version="v2"), prompt_version="v1", log=False
    )
    assert client.requests[0]["system"][0]["text"] == PROMPTS["v1"]
    assert result.prompt_version == "v1"
    assert dict(os.environ) == env_before  # the environment is not mutated

    bad = run_agent("q", client=FakeClient(), settings=settings(), prompt_version="v9", log=False)
    assert bad.status == "error" and bad.stopped_by == "config_error"
    assert "v9" in (bad.error or "")


class ClosableFakeClient(FakeClient):
    def __init__(self, *script: Any, **kwargs: Any) -> None:
        super().__init__(*script, **kwargs)
        self.closed = 0

    async def close(self) -> None:
        self.closed += 1


def test_client_created_by_run_agent_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    created: list[ClosableFakeClient] = []

    def factory(**kwargs: Any) -> ClosableFakeClient:
        assert set(kwargs) == {"timeout", "max_retries"}
        created.append(ClosableFakeClient(message("end_turn", text("done"))))
        return created[-1]

    monkeypatch.setattr(anthropic, "AsyncAnthropic", factory)
    result = run_agent("q", settings=settings(), log=False)
    assert result.status == "ok" and result.answer == "done"  # behaviour unchanged
    assert len(created) == 1 and created[0].closed == 1

    # Closed also when the run ends in an error.
    def failing(**kwargs: Any) -> ClosableFakeClient:
        created.append(ClosableFakeClient(anthropic.APIConnectionError(request=REQUEST)))
        return created[-1]

    created.clear()
    monkeypatch.setattr(anthropic, "AsyncAnthropic", failing)
    result = run_agent("q", settings=settings(), log=False)
    assert result.status == "error" and result.stopped_by == "api_error"
    assert created[0].closed == 1


def test_client_passed_in_is_never_closed() -> None:
    client = ClosableFakeClient(message("end_turn", text("done")))
    result = run_agent("q", client=client, settings=settings(), log=False)
    assert result.status == "ok"
    assert client.closed == 0


def test_tool_output_is_kept_redacted_cut_and_never_dumped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    client = FakeClient(
        message(
            "tool_use",
            tool("t1", "table_stats", {"schema": "shop"}),
            tool("t2", f"no_such_tool_{FAKE_KEY}", {}),
        ),
        message("end_turn", text("done")),
    )
    result = run_agent("q", client=client, settings=settings(), log=False)
    stats, unknown = result.tool_calls

    sent = tool_results(client.requests[1])[0]["content"]  # what the model received
    assert len(sent) > TOOL_OUTPUT_KEEP_CHARS  # table_stats is long: the kept copy is cut
    assert stats.output == sent[:TOOL_OUTPUT_KEEP_CHARS]
    assert unknown.is_error and unknown.output is not None
    assert FAKE_KEY not in unknown.output and "[REDACTED]" in unknown.output

    # Excluded from every default dump: telemetry row, --json, AgentResult dump.
    assert "output" not in row_params(result)["tool_calls"].obj[0]
    assert "output" not in json.loads(cli.format_json(result))["tool_calls"][0]
    assert "output" not in result.model_dump(mode="json")["tool_calls"][0]


def test_published_prompt_v1_is_frozen() -> None:
    # v1 stays byte-for-byte as it was run, so eval results recorded as v1 stay comparable.
    # Change the prompt by adding a new version, never by editing an old one.
    digest = hashlib.sha256(PROMPTS["v1"].encode()).hexdigest()
    assert digest == "fdb78ee8612481ff2c6c237cd5625f740846e86ee7245140dd9cdb48e5cb346e"


# --- Config and cost -------------------------------------------------------------------------


def test_load_settings() -> None:
    env = {"ANTHROPIC_MODEL": "m", "AGENT_RO_DATABASE_URL": "postgresql://x"}
    s = load_settings(env)
    assert s.effort is None and s.effort_label == "default"
    assert s.prices == Prices()
    assert (s.max_turns, s.max_retries) == (8, 2)
    assert s.prompt_version == DEFAULT_PROMPT_VERSION
    assert load_settings(env | {"AGENT_PROMPT_VERSION": "v1"}).prompt_version == "v1"

    s = load_settings(env | {"PRICE_INPUT_PER_MTOK": "0.10", "ANTHROPIC_MAX_RETRIES": "0"})
    assert s.prices.input == Decimal("0.10") and s.max_retries == 0

    with pytest.raises(ConfigError, match="ANTHROPIC_MODEL"):
        load_settings({"AGENT_RO_DATABASE_URL": "postgresql://x"})
    with pytest.raises(ConfigError, match="ANTHROPIC_EFFORT"):
        load_settings(env | {"ANTHROPIC_EFFORT": "extreme"})
    with pytest.raises(ConfigError, match="AGENT_RUN_TIMEOUT_S"):
        load_settings(env | {"AGENT_RUN_TIMEOUT_S": "-1"})
    with pytest.raises(ConfigError, match="AGENT_PROMPT_VERSION"):
        load_settings(env | {"AGENT_PROMPT_VERSION": "v9"})
    with pytest.raises(ValueError, match="unknown prompt version"):
        settings(prompt_version="v9")


def test_config_error_is_status_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_MODEL", raising=False)
    result = run_agent("q", client=FakeClient(), log=False)
    assert result.status == "error"
    assert result.stopped_by == "config_error"
    assert "ANTHROPIC_MODEL" in result.answer


def test_cost() -> None:
    usage = Usage(
        input_tokens=1_000_000,
        output_tokens=200_000,
        cache_read_input_tokens=500_000,
        cache_creation_input_tokens=100_000,
    )
    full = Prices(
        input=Decimal("0.10"),
        output=Decimal("0.50"),
        cache_read=Decimal("0.01"),
        cache_write=Decimal("0.125"),
    )
    # 0.10 + 0.5 * 0.2 + 0.01 * 0.5 + 0.125 * 0.1
    assert run_cost(usage, full) == Decimal("0.217500")
    assert run_cost(usage, Prices()) is None
    assert run_cost(usage, Prices(input=Decimal(1))) is None  # output price missing
    # Cache tokens were used but their prices are not set: unknown, not 0.
    assert run_cost(usage, Prices(input=Decimal(1), output=Decimal(1))) is None
    no_cache = Usage(input_tokens=1000, output_tokens=1000)
    assert run_cost(no_cache, Prices(input=Decimal(1), output=Decimal(2))) == Decimal("0.003000")


def test_result_cost_is_null_without_prices() -> None:
    client = FakeClient(message("end_turn", text("ok")))
    result = run_agent("q", client=client, settings=settings(prices=Prices()), log=False)
    assert result.cost_usd is None
    assert "not computed" in cli.format_text(result)
    assert json.loads(cli.format_json(result))["cost_usd"] is None


# --- Telemetry -------------------------------------------------------------------------------


def test_run_is_logged() -> None:
    client = FakeClient(message("end_turn", text("ok")))
    result = run_agent("q", case_id="test-case", client=client, settings=settings(), log=False)
    assert log_run(result, database_url("TELEMETRY_DATABASE_URL")) is True
    params = row_params(result)
    assert params["case_id"] == "test-case"
    assert params["input_tokens"] == 100 and params["cache_read"] == 50


def test_telemetry_failure_does_not_break_the_answer(caplog: pytest.LogCaptureFixture) -> None:
    client = FakeClient(message("end_turn", text("the answer")))
    broken = settings(telemetry_url="postgresql://telemetry_writer:wrong@127.0.0.1:1/shop")
    with caplog.at_level(logging.WARNING, logger="agent.telemetry"):
        result = run_agent("q", client=client, settings=broken)
    assert result.status == "ok" and result.answer == "the answer"
    assert "could not log run" in caplog.text


# --- The API key never leaks -----------------------------------------------------------------


def test_api_key_never_appears(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("ANTHROPIC_API_KEY", FAKE_KEY)
    # Worst case: an error message that contains the key.
    # BadRequestError: the agent includes the server's message text for this kind of error.
    leaky = anthropic.BadRequestError(
        f"invalid header x-api-key {FAKE_KEY}",
        response=httpx2.Response(400, request=REQUEST),
        body=None,
    )
    client = FakeClient(
        message("tool_use", tool("t", "current_locks", {})),
        leaky,
    )
    s = settings()
    monkeypatch.setattr(
        cli, "run_agent", lambda q, case_id=None: run_agent(q, client=client, settings=s)
    )

    with caplog.at_level(logging.DEBUG):
        exit_code = cli.main(["ask", "q", "--json"])
    out = capsys.readouterr()
    result_json = json.loads(out.out)

    assert exit_code == 1 and result_json["status"] == "error"
    assert "[REDACTED]" in result_json["error"]
    for where, content in {
        "stdout": out.out,
        "stderr": out.err,
        "logs": caplog.text,
        "requests": repr(client.requests),
    }.items():
        assert FAKE_KEY not in content, where

    # The MCP child process does not inherit the key.
    params = server_params(s.agent_ro_url)
    assert "ANTHROPIC_API_KEY" not in (params.env or {})
    assert FAKE_KEY not in repr(params)


def test_mcp_child_env_is_minimal() -> None:
    env = {
        "ANTHROPIC_API_KEY": FAKE_KEY,
        "TELEMETRY_DATABASE_URL": "postgresql://telemetry_writer:secret@h/db",
        "MCP_DEAD_RATIO_FLAG": "0.3",
        "AGENT_RO_DATABASE_URL": "ignored",
    }
    params = server_params("postgresql://agent_ro:pw@h/db", env)
    assert params.env == {
        "MCP_DEAD_RATIO_FLAG": "0.3",
        "AGENT_RO_DATABASE_URL": "postgresql://agent_ro:pw@h/db",
    }


# --- Live (real API, costs money) ------------------------------------------------------------


@pytest.mark.live
def test_live_orders_question() -> None:
    if not os.environ.get("ANTHROPIC_API_KEY"):
        pytest.skip("ANTHROPIC_API_KEY is not set")
    result = run_agent("The orders page got slow this week. Why?", case_id="live-test")
    assert result.status == "ok", result.error
    assert "customer_id" in result.answer
    assert "CONCURRENTLY" in result.answer
    assert {"top_slow_queries", "explain_query"} & {c.name for c in result.tool_calls}
