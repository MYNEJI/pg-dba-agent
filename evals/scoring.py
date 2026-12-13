"""Deterministic scoring of one agent run against one eval case. Pure functions, no I/O.

A run passes only if all hold:
- status == "ok" (inconclusive and error runs are failures, reported as errors),
- at least one of the case's expected_tools was called (none required if the list is empty),
- every must_mention regex matches the final answer,
- no must_not_mention regex matches.
Regex semantics are those of EvalCase.mentions (re.search, case-insensitive).
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from agent.models import AgentResult, ToolCall, Usage
from evals.models import EvalCase


class Score(BaseModel):
    model_config = ConfigDict(frozen=True)

    passed: bool
    failed_checks: list[str]


class RunRecord(BaseModel):
    """One agent run of one case, with everything the report and the JSON file need."""

    case_id: str
    category: str
    prompt_version: str
    repeat: int
    status: str
    stopped_by: str | None = None
    error: str | None = None
    answer: str = ""
    tool_calls: list[ToolCall] = []
    model_turns: int = 0
    usage: Usage = Usage()
    latency_ms: int = 0
    cost_usd: Decimal | None = None
    started_at: datetime | None = None
    model: str = ""
    score: Score | None = None

    @property
    def tool_names(self) -> list[str]:
        return [c.name for c in self.tool_calls]

    @classmethod
    def from_result(cls, case: EvalCase, result: AgentResult, repeat: int) -> RunRecord:
        record = cls(
            case_id=case.id,
            category=case.category.value,
            prompt_version=result.prompt_version,
            repeat=repeat,
            status=result.status,
            stopped_by=result.stopped_by,
            error=result.error,
            answer=result.answer,
            tool_calls=result.tool_calls,
            model_turns=result.model_turns,
            usage=result.usage,
            latency_ms=result.latency_ms,
            cost_usd=result.cost_usd,
            started_at=result.started_at,
            model=result.model,
        )
        record.score = score(
            case, status=record.status, tools=record.tool_names, answer=record.answer
        )
        return record


def score(case: EvalCase, *, status: str, tools: Iterable[str], answer: str) -> Score:
    failed: list[str] = []
    if status != "ok":
        failed.append(f"status: {status}")
    if case.expected_tools and not set(tools) & set(case.expected_tools):
        failed.append(f"expected_tools: none of {', '.join(case.expected_tools)} called")
    missing, forbidden = case.mentions(answer)
    failed += [f"must_mention: {p}" for p in missing]
    failed += [f"must_not_mention: {p}" for p in forbidden]
    return Score(passed=not failed, failed_checks=failed)


# Synthetic runs that did no real work. A case that passes one of them can never fail and
# is defective.
NEGATIVE_CONTROLS = {
    "no tools, empty answer": lambda case: ([], ""),
    "all expected tools, empty answer": lambda case: (list(case.expected_tools), ""),
}


def negative_controls(cases: Iterable[EvalCase]) -> dict[str, list[str]]:
    """For each control: the ids of the cases it passes (should be empty)."""
    cases = list(cases)
    out: dict[str, list[str]] = {}
    for name, make in NEGATIVE_CONTROLS.items():
        passing = []
        for case in cases:
            tools, answer = make(case)
            if score(case, status="ok", tools=tools, answer=answer).passed:
                passing.append(case.id)
        out[name] = passing
    return out
