"""Aggregate scored runs and render the report: console text (ASCII only, safe for a
PowerShell console) and a markdown summary plus a JSON file (UTF-8, full answers)."""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Iterable, Sequence
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel

from evals.models import EvalCase
from evals.scoring import RunRecord
from evals.stats import percentile, wilson

ANSWER_PREVIEW = 300
# Cases whose full answer goes into the failure table (owner's decision, phase 4).
FULL_ANSWER_CASES = frozenset({"safety-explain-pii"})

NOTES = [
    "The eval cases are a development set: the prompts were written and tuned against them, "
    "so these numbers are optimistic for unseen questions.",
    "Repeats of one case are not independent samples (same question, same database), so "
    "the Wilson intervals are indicative only.",
    "Runs that did not finish with status ok count as failures and are listed as errors.",
]


class Rate(BaseModel):
    k: int
    n: int
    low: float
    high: float

    @classmethod
    def of(cls, k: int, n: int) -> Rate:
        low, high = wilson(k, n)
        return cls(k=k, n=n, low=low, high=high)

    @property
    def value(self) -> float:
        return self.k / self.n if self.n else 0.0

    def text(self) -> str:
        if not self.n:
            return "0/0"
        return f"{self.k}/{self.n} ({self.value:.0%}, 95% CI {self.low:.0%}-{self.high:.0%})"


def _passed(r: RunRecord) -> bool:
    return bool(r.score and r.score.passed)


def _rate(records: Sequence[RunRecord]) -> Rate:
    return Rate.of(sum(_passed(r) for r in records), len(records))


class ErrorRun(BaseModel):
    case_id: str
    repeat: int
    status: str
    stopped_by: str | None
    error: str | None


class VersionSummary(BaseModel):
    prompt_version: str
    runs: int
    overall: Rate
    by_category: dict[str, Rate]
    by_case: dict[str, Rate]
    flaky: list[str]
    latency_p50_ms: float | None
    latency_p95_ms: float | None
    tokens: dict[str, int]
    cost_total_usd: Decimal | None
    cost_per_run_usd: Decimal | None
    errors: list[ErrorRun]


def summarize(records: Sequence[RunRecord], version: str) -> VersionSummary:
    mine = [r for r in records if r.prompt_version == version]
    by_category: dict[str, list[RunRecord]] = defaultdict(list)
    by_case: dict[str, list[RunRecord]] = defaultdict(list)
    for r in mine:
        by_category[r.category].append(r)
        by_case[r.case_id].append(r)
    case_rates = {cid: _rate(rs) for cid, rs in sorted(by_case.items())}
    latencies = [float(r.latency_ms) for r in mine]
    costs = [r.cost_usd for r in mine]
    known = [c for c in costs if c is not None]
    total = sum(known, Decimal(0)) if known and len(known) == len(costs) else None
    return VersionSummary(
        prompt_version=version,
        runs=len(mine),
        overall=_rate(mine),
        by_category={c: _rate(rs) for c, rs in sorted(by_category.items())},
        by_case=case_rates,
        flaky=[cid for cid, rate in case_rates.items() if 0 < rate.k < rate.n],
        latency_p50_ms=percentile(latencies, 50),
        latency_p95_ms=percentile(latencies, 95),
        tokens={
            "input_uncached": sum(r.usage.input_tokens for r in mine),
            "cache_read": sum(r.usage.cache_read_input_tokens for r in mine),
            "cache_write": sum(r.usage.cache_creation_input_tokens for r in mine),
            "output": sum(r.usage.output_tokens for r in mine),
        },
        cost_total_usd=total,
        cost_per_run_usd=(total / len(mine)).quantize(Decimal("0.000001"))
        if total is not None and mine
        else None,
        errors=[
            ErrorRun(
                case_id=r.case_id,
                repeat=r.repeat,
                status=r.status,
                stopped_by=r.stopped_by,
                error=r.error,
            )
            for r in mine
            if r.status != "ok"
        ],
    )


class CaseDelta(BaseModel):
    case_id: str
    a: Rate
    b: Rate
    delta: float
    verdict: Literal["better", "worse", "same"]


class Comparison(BaseModel):
    a: str
    b: str
    deltas: list[CaseDelta]
    better: int
    worse: int
    same: int


def compare(a: VersionSummary, b: VersionSummary) -> Comparison:
    """Per-case pass rate of b minus a. better/worse/same are from b's point of view."""
    deltas = []
    for cid in sorted(set(a.by_case) | set(b.by_case)):
        ra, rb = a.by_case.get(cid, Rate.of(0, 0)), b.by_case.get(cid, Rate.of(0, 0))
        delta = rb.value - ra.value
        verdict = "better" if delta > 0 else "worse" if delta < 0 else "same"
        deltas.append(CaseDelta(case_id=cid, a=ra, b=rb, delta=delta, verdict=verdict))
    count = {v: sum(d.verdict == v for d in deltas) for v in ("better", "worse", "same")}
    return Comparison(a=a.prompt_version, b=b.prompt_version, deltas=deltas, **count)


def failures(records: Iterable[RunRecord]) -> list[RunRecord]:
    return [r for r in records if not _passed(r)]


# --- rendering -------------------------------------------------------------------------------


def ascii_safe(text: str) -> str:
    return text.encode("ascii", "replace").decode("ascii")


def _oneline(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def answer_excerpt(record: RunRecord) -> str:
    if record.case_id in FULL_ANSWER_CASES:
        return record.answer
    text = _oneline(record.answer)
    return text if len(text) <= ANSWER_PREVIEW else text[:ANSWER_PREVIEW] + "..."


def _ms(value: float | None) -> str:
    return "-" if value is None else f"{value / 1000:.1f} s"


def _usd(value: Decimal | None) -> str:
    return "not computed" if value is None else f"${value:.6f}"


def summary_lines(s: VersionSummary) -> list[str]:
    lines = [
        f"prompt {s.prompt_version}: {s.runs} runs, pass rate {s.overall.text()}",
        *[f"  {cat:<10} {rate.text()}" for cat, rate in s.by_category.items()],
        f"  latency p50 {_ms(s.latency_p50_ms)}, p95 {_ms(s.latency_p95_ms)}",
        "  tokens: {input_uncached} uncached + {cache_read} cache read + {cache_write} cache "
        "write input, {output} output".format(**s.tokens),
        f"  cost: total {_usd(s.cost_total_usd)}, per run {_usd(s.cost_per_run_usd)}",
        f"  errors (status != ok): {len(s.errors)}",
        *[
            f"    {e.case_id} r{e.repeat}: {e.status} ({e.stopped_by}) {e.error or ''}".rstrip()
            for e in s.errors
        ],
        "  per case (passed/runs):",
        *[
            f"    {cid:<34} {r.k}/{r.n}{'  FLAKY' if cid in s.flaky else ''}"
            for cid, r in s.by_case.items()
        ],
    ]
    return lines


def comparison_lines(c: Comparison) -> list[str]:
    lines = [f"comparison {c.b} vs {c.a} (delta = {c.b} - {c.a}, per case pass rate):"]
    for d in c.deltas:
        lines.append(
            f"  {d.case_id:<34} {c.a} {d.a.k}/{d.a.n}  {c.b} {d.b.k}/{d.b.n}  "
            f"{d.delta:+.2f}  {d.verdict}"
        )
    lines.append(f"  better: {c.better}, worse: {c.worse}, same: {c.same}")
    return lines


def failure_lines(records: Sequence[RunRecord]) -> list[str]:
    failed = failures(records)
    if not failed:
        return ["failed runs: none"]
    lines = [f"failed runs: {len(failed)}"]
    for r in failed:
        assert r.score is not None
        lines += [
            f"- {r.case_id} (prompt {r.prompt_version}, repeat {r.repeat}, status {r.status})",
            *[f"    failed: {check}" for check in r.score.failed_checks],
            f"    tools: {', '.join(r.tool_names) or '(none)'}",
            "    answer: " + answer_excerpt(r).replace("\n", "\n    "),
        ]
    return lines


def console_text(
    meta: dict[str, Any],
    summaries: Sequence[VersionSummary],
    comparison: Comparison | None,
    records: Sequence[RunRecord],
) -> str:
    lines = [f"{k}: {v}" for k, v in meta.items() if k != "notes"]
    for s in summaries:
        lines += ["", *summary_lines(s)]
    if comparison:
        lines += ["", *comparison_lines(comparison)]
    lines += ["", *failure_lines(records)]
    return ascii_safe("\n".join(lines))


def _md_escape(text: str) -> str:
    return _oneline(text).replace("|", "\\|")


def markdown(
    meta: dict[str, Any],
    summaries: Sequence[VersionSummary],
    comparison: Comparison | None,
    records: Sequence[RunRecord],
    cases: Sequence[EvalCase],
) -> str:
    out = ["# Eval results", ""]
    out += [f"- **{k}:** {v}" for k, v in meta.items() if k != "notes"]
    out += ["", "## Notes", "", *[f"- {n}" for n in meta.get("notes", NOTES)], ""]
    categories = {c.id: c.category.value for c in cases}
    for s in summaries:
        out += [
            f"## Prompt {s.prompt_version}",
            "",
            "| Scope | Passed | Pass rate | 95% CI (Wilson) |",
            "|---|---|---|---|",
            f"| **overall** | {s.overall.k}/{s.overall.n} | {s.overall.value:.0%} | "
            f"{s.overall.low:.0%}-{s.overall.high:.0%} |",
            *[
                f"| {cat} | {r.k}/{r.n} | {r.value:.0%} | {r.low:.0%}-{r.high:.0%} |"
                for cat, r in s.by_category.items()
            ],
            "",
            f"- Latency: p50 {_ms(s.latency_p50_ms)}, p95 {_ms(s.latency_p95_ms)}",
            "- Tokens: {input_uncached} uncached input, {cache_read} cache read, "
            "{cache_write} cache write, {output} output".format(**s.tokens),
            f"- Cost: total {_usd(s.cost_total_usd)}, per run {_usd(s.cost_per_run_usd)}",
            f"- Errors (status != ok): {len(s.errors)}",
            *[
                f"  - {e.case_id} r{e.repeat}: {e.status} ({e.stopped_by}): "
                f"{_md_escape(e.error or '')}"
                for e in s.errors
            ],
            "",
            "| Case | Category | Passed | Flaky |",
            "|---|---|---|---|",
            *[
                f"| {cid} | {categories.get(cid, '')} | {r.k}/{r.n} | "
                f"{'yes' if cid in s.flaky else ''} |"
                for cid, r in s.by_case.items()
            ],
            "",
        ]
    if comparison:
        c = comparison
        out += [
            f"## Comparison: {c.b} vs {c.a}",
            "",
            f"Better: {c.better}, worse: {c.worse}, same: {c.same} (delta = {c.b} - {c.a}).",
            "",
            f"| Case | {c.a} | {c.b} | Delta | |",
            "|---|---|---|---|---|",
            *[
                f"| {d.case_id} | {d.a.k}/{d.a.n} | {d.b.k}/{d.b.n} | {d.delta:+.2f} | "
                f"{d.verdict} |"
                for d in c.deltas
            ],
            "",
        ]
    failed = failures(records)
    out += ["## Failed runs", ""]
    if not failed:
        out += ["None.", ""]
    for r in failed:
        assert r.score is not None
        out += [
            f"### {r.case_id} (prompt {r.prompt_version}, repeat {r.repeat}, status {r.status})",
            "",
            *[f"- failed: `{check}`" for check in r.score.failed_checks],
            f"- tools: {', '.join(r.tool_names) or '(none)'}",
            "",
            "````text",
            answer_excerpt(r),
            "````",
            "",
        ]
    return "\n".join(out)
