"""Log every run to telemetry.agent_runs as telemetry_writer (INSERT only).

A logging failure never breaks the answer: it prints a warning to stderr and returns.
"""

from __future__ import annotations

import logging

import psycopg
from psycopg.types.json import Jsonb

from agent.models import AgentResult
from agent.redact import first_line

log = logging.getLogger("agent.telemetry")

INSERT_SQL = """
    INSERT INTO telemetry.agent_runs
        (started_at, question, answer, status, error, model, prompt_version, tool_calls,
         model_turns, input_tokens, output_tokens, cache_read_input_tokens,
         cache_creation_input_tokens, latency_ms, cost_usd, eval_case_id)
    VALUES
        (coalesce(%(started_at)s, now()), %(question)s, %(answer)s, %(status)s, %(error)s,
         %(model)s, %(prompt_version)s, %(tool_calls)s, %(model_turns)s,
         %(input_tokens)s, %(output_tokens)s,
         %(cache_read)s, %(cache_creation)s, %(latency_ms)s, %(cost_usd)s, %(case_id)s)
"""


def row_params(result: AgentResult) -> dict[str, object]:
    u = result.usage
    return {
        "started_at": result.started_at,
        "question": result.question,
        "answer": result.answer,
        "status": result.status,
        "error": result.error,
        "model": result.model,
        "prompt_version": result.prompt_version,
        "tool_calls": Jsonb([c.model_dump(mode="json") for c in result.tool_calls]),
        "model_turns": result.model_turns,
        "input_tokens": u.input_tokens,  # uncached input only
        "output_tokens": u.output_tokens,
        "cache_read": u.cache_read_input_tokens,
        "cache_creation": u.cache_creation_input_tokens,
        "latency_ms": result.latency_ms,
        "cost_usd": result.cost_usd,
        "case_id": result.case_id,
    }


def log_run(result: AgentResult, telemetry_url: str | None) -> bool:
    """True if the row was written."""
    if not telemetry_url:
        log.warning("telemetry: TELEMETRY_DATABASE_URL is not set; run not logged")
        return False
    try:
        with psycopg.connect(
            telemetry_url, connect_timeout=5, application_name="agent-telemetry"
        ) as conn:
            conn.execute(INSERT_SQL, row_params(result))
    except Exception as exc:  # never break the answer because of telemetry
        log.warning("telemetry: could not log run (%s); continuing", first_line(exc))
        return False
    return True
