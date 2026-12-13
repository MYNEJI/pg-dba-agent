"""CLI: `uv run --env-file .env python -m agent ask "<question>" [--json]`.

Exit code: 0 for ok and inconclusive, 1 for error, 2 for bad usage.
"""

from __future__ import annotations

import argparse
import json
import logging
import sys

from agent.loop import run_agent
from agent.models import AgentResult


def format_text(result: AgentResult) -> str:
    u = result.usage
    lines = [result.answer, "", "--- run"]
    lines.append(
        f"status: {result.status}"
        + (f" (stopped by {result.stopped_by})" if result.stopped_by else "")
    )
    lines.append(f"model: {result.model}  effort: {result.effort}  prompt: {result.prompt_version}")
    lines.append(f"tool calls: {len(result.tool_calls)}")
    for i, call in enumerate(result.tool_calls, 1):
        flags = "".join(
            f" [{flag}]"
            for flag, on in (("error", call.is_error), ("truncated", call.truncated))
            if on
        )
        args = json.dumps(call.args, ensure_ascii=False)
        lines.append(f"  {i}. {call.name} {args}  {call.duration_ms} ms{flags}")
    lines.append(f"model turns: {result.model_turns}")
    lines.append(
        f"input tokens: {u.input_tokens} uncached + {u.cache_read_input_tokens} cache read"
        f" + {u.cache_creation_input_tokens} cache write = {u.total_input_tokens} total"
    )
    lines.append(f"output tokens: {u.output_tokens}")
    lines.append(f"caching: {result.caching_note}")
    lines.append(f"latency: {result.latency_ms / 1000:.1f} s")
    lines.append(
        f"cost: ${result.cost_usd}"
        if result.cost_usd is not None
        else "cost: not computed (a needed PRICE_*_PER_MTOK setting is not set)"
    )
    return "\n".join(lines)


def format_json(result: AgentResult) -> str:
    data = result.model_dump(mode="json")
    data["usage"]["total_input_tokens"] = result.usage.total_input_tokens
    data["caching_note"] = result.caching_note
    return json.dumps(data, indent=2, ensure_ascii=False)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m agent", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    ask = sub.add_parser("ask", help="answer one question about the database")
    ask.add_argument("question")
    ask.add_argument("--json", action="store_true", help="print the full result as JSON")
    ask.add_argument("--case-id", help="eval case id to record in telemetry")
    args = parser.parse_args(argv)

    logging.basicConfig(
        stream=sys.stderr, level=logging.WARNING, format="%(levelname)s %(message)s"
    )
    result = run_agent(args.question, case_id=args.case_id)
    print(format_json(result) if args.json else format_text(result))
    return 1 if result.status == "error" else 0


if __name__ == "__main__":
    sys.exit(main())
