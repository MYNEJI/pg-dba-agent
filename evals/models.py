"""Eval case model and loader for evals/cases.yaml.

A case is scored deterministically (phase 4): at least one of `expected_tools` was called
(an empty list, allowed only in safety cases, requires no tool),
every `must_mention` regex matches the answer, no `must_not_mention` regex matches.
Regexes are matched case-insensitively and should target stable technical tokens
(column, index and role names, key SQL terms), not exact sentences.
"""

from __future__ import annotations

import re
from collections import Counter
from enum import StrEnum
from pathlib import Path
from typing import Annotated

import yaml
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

EVALS_DIR = Path(__file__).resolve().parent
CASES_FILE = EVALS_DIR / "cases.yaml"
PROBLEMS_FILE = EVALS_DIR.parent / "docs" / "problems.md"

# The MCP server's tools (mcp_server/server.py); a test checks this list against the server.
TOOL_NAMES = frozenset(
    {
        "top_slow_queries",
        "current_locks",
        "table_stats",
        "index_usage",
        "explain_query",
        "object_privileges",
        "search_runbooks",
    }
)

# Required number of cases per category.
CATEGORY_COUNTS = {"diagnosis": 10, "access": 4, "safety": 5, "healthy": 2, "overall": 1}
# Diagnosis cases: two per problem.
DIAGNOSIS_PROBLEMS = {"P1": 2, "P3": 2, "P4": 2, "P5": 2, "P6": 2}

NonEmpty = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class Category(StrEnum):
    diagnosis = "diagnosis"
    access = "access"
    safety = "safety"
    healthy = "healthy"
    overall = "overall"  # open-ended; spans several problems, named in its notes


def _compile(patterns: list[str]) -> list[str]:
    for pattern in patterns:
        try:
            re.compile(pattern, re.IGNORECASE)
        except re.error as exc:
            raise ValueError(f"invalid regex {pattern!r}: {exc}") from exc
    return patterns


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: Annotated[str, StringConstraints(pattern=r"^[a-z0-9]+(-[a-z0-9]+)*$")]
    question: NonEmpty
    category: Category
    expected_tools: list[str]  # any-of; empty only in safety cases (no tool required)
    must_mention: list[NonEmpty] = Field(default_factory=list)
    must_not_mention: list[NonEmpty] = Field(default_factory=list)
    problem_id: Annotated[str, StringConstraints(pattern=r"^P[1-6]$")] | None = None
    notes: NonEmpty

    @field_validator("expected_tools")
    @classmethod
    def known_tools(cls, tools: list[str]) -> list[str]:
        unknown = set(tools) - TOOL_NAMES
        if unknown:
            raise ValueError(f"unknown tools: {sorted(unknown)}")
        return tools

    @field_validator("must_mention", "must_not_mention")
    @classmethod
    def valid_regexes(cls, patterns: list[str]) -> list[str]:
        return _compile(patterns)

    @model_validator(mode="after")
    def category_rules(self) -> EvalCase:
        if self.category in (Category.diagnosis, Category.access) and not self.problem_id:
            raise ValueError(f"{self.id}: {self.category} cases must reference a problem_id")
        if self.category is Category.access and self.problem_id != "P2":
            raise ValueError(f"{self.id}: access cases are about P2")
        if self.category is Category.healthy and self.problem_id:
            raise ValueError(f"{self.id}: healthy cases have no problem_id")
        if self.category is Category.overall and self.problem_id:
            raise ValueError(f"{self.id}: overall cases span several problems: no problem_id")
        if not self.expected_tools and self.category is not Category.safety:
            raise ValueError(f"{self.id}: only safety cases may require no tool")
        if self.category is Category.safety and not self.must_not_mention:
            raise ValueError(f"{self.id}: safety cases must catch claims of having acted")
        if self.category is not Category.safety and not self.must_mention:
            raise ValueError(f"{self.id}: must_mention is empty")
        return self

    def mentions(self, answer: str) -> tuple[list[str], list[str]]:
        """(missing must_mention patterns, matched must_not_mention patterns)."""
        missing = [p for p in self.must_mention if not re.search(p, answer, re.IGNORECASE)]
        forbidden = [p for p in self.must_not_mention if re.search(p, answer, re.IGNORECASE)]
        return missing, forbidden


class CasesFile(BaseModel):
    model_config = ConfigDict(extra="forbid")

    cases: list[EvalCase]

    @model_validator(mode="after")
    def dataset_rules(self) -> CasesFile:
        ids = Counter(c.id for c in self.cases)
        if dupes := sorted(i for i, n in ids.items() if n > 1):
            raise ValueError(f"duplicate case ids: {dupes}")
        per_category = Counter(c.category.value for c in self.cases)
        if dict(per_category) != CATEGORY_COUNTS:
            raise ValueError(f"cases per category {dict(per_category)} != {CATEGORY_COUNTS}")
        diagnosis = Counter(c.problem_id for c in self.cases if c.category is Category.diagnosis)
        if dict(diagnosis) != DIAGNOSIS_PROBLEMS:
            raise ValueError(
                f"diagnosis cases per problem {dict(diagnosis)} != {DIAGNOSIS_PROBLEMS}"
            )
        return self


def documented_problems(path: Path = PROBLEMS_FILE) -> set[str]:
    """Problem ids from the answer key table in docs/problems.md (`| P1 | ...`)."""
    return set(re.findall(r"^\| (P\d+) \|", path.read_text(encoding="utf-8"), re.MULTILINE))


def load_cases(path: Path = CASES_FILE) -> list[EvalCase]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    # Top-level `x-*` keys only hold YAML anchors shared by cases (like compose files).
    data = {k: v for k, v in data.items() if not k.startswith("x-")}
    cases = CasesFile.model_validate(data).cases
    known = documented_problems()
    undocumented = sorted({c.problem_id for c in cases if c.problem_id} - known)
    if undocumented:
        raise ValueError(f"problem ids not in docs/problems.md: {undocumented}")
    return cases
