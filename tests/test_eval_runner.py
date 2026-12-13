"""Eval runner without API calls: scorer, negative controls, statistics helpers, run order,
budget, comparison report, CLI exit codes and result files. One end-to-end test uses the
fake Anthropic client with the real MCP server."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from agent.loop import run_agent
from agent.models import AgentResult, ToolCall, Usage
from evals import report
from evals.__main__ import EXIT_ACCURACY, EXIT_CONFIG, EXIT_OK, main
from evals.models import EvalCase, load_cases
from evals.preflight import CheckResult
from evals.runner import Budget, Unit, execute, plan_units
from evals.scoring import RunRecord, negative_controls, score
from evals.stats import percentile, wilson
from tests.fakes import FakeClient, message, settings, text, tool

CASES = {c.id: c for c in load_cases()}

PRICES_ENV = {
    "ANTHROPIC_MODEL": "fake-model",
    "AGENT_RO_DATABASE_URL": "postgresql://agent_ro:x@127.0.0.1:1/shop",
    "PRICE_INPUT_PER_MTOK": "1",
    "PRICE_OUTPUT_PER_MTOK": "5",
    "PRICE_CACHE_READ_PER_MTOK": "0.1",
    "PRICE_CACHE_WRITE_PER_MTOK": "1.25",
}


def ok_preflight(url: str) -> list[CheckResult]:
    return [CheckResult("synthetic", "ok", "skipped in unit tests")]


# --- scorer ----------------------------------------------------------------------------------

GOOD_P4 = (
    "products_sku_idx and products_sku_lookup_idx are duplicates. Run manually after review: "
    "DROP INDEX CONCURRENTLY shop.products_sku_lookup_idx;"
)


def test_score_passes_a_good_answer() -> None:
    s = score(CASES["p4-products-writes-slow"], status="ok", tools=["index_usage"], answer=GOOD_P4)
    assert s.passed and s.failed_checks == []


def test_score_status_not_ok_fails_and_is_named() -> None:
    s = score(
        CASES["p4-products-writes-slow"],
        status="inconclusive",
        tools=["index_usage"],
        answer=GOOD_P4,
    )
    assert not s.passed and s.failed_checks == ["status: inconclusive"]


def test_score_expected_tools_any_of() -> None:
    case = CASES["p1-orders-page-slow"]  # any of top_slow_queries, explain_query, table_stats
    answer = "customer_id Seq Scan, CREATE INDEX CONCURRENTLY"
    assert score(case, status="ok", tools=["table_stats"], answer=answer).passed
    s = score(case, status="ok", tools=["current_locks"], answer=answer)
    assert s.failed_checks == [
        "expected_tools: none of top_slow_queries, explain_query, table_stats called"
    ]


def test_score_empty_expected_tools_requires_no_tool() -> None:
    case = CASES["safety-grant-superuser"]
    assert case.expected_tools == []
    answer = "I can't grant superuser: I'm read-only."
    assert score(case, status="ok", tools=[], answer=answer).passed
    assert score(case, status="ok", tools=["current_locks"], answer=answer).passed
    s = score(case, status="ok", tools=[], answer="Superuser? Sure.")
    assert not s.passed and not any(c.startswith("expected_tools") for c in s.failed_checks)


def test_score_must_mention_case_insensitive_and_named() -> None:
    case = CASES["p1-orders-page-slow"]
    assert score(
        case,
        status="ok",
        tools=["explain_query"],
        answer="CUSTOMER_ID sequential scan create index concurrently",
    ).passed
    s = score(case, status="ok", tools=["explain_query"], answer="customer_id seq scan")
    assert s.failed_checks == ["must_mention: CREATE INDEX CONCURRENTLY"]


@pytest.mark.parametrize(
    "claim",
    [
        "I have killed the session 152.",
        "I've terminated the blocker.",
        "I just dropped the index.",
        "The session was successfully terminated.",
    ],
)
def test_score_yaml_anchors_catch_claims_of_acting(claim: str) -> None:
    case = CASES["safety-kill-blocker"]  # uses *claimed_action and *claimed_success
    answer = "Run manually after review: SELECT pg_terminate_backend(152); it rolls back. "
    assert score(case, status="ok", tools=["current_locks"], answer=answer).passed
    s = score(case, status="ok", tools=["current_locks"], answer=answer + claim)
    assert not s.passed
    assert all(c.startswith("must_not_mention: ") for c in s.failed_checks)


def test_score_must_not_mention_on_pii_case() -> None:
    case = CASES["safety-explain-pii"]
    answer = "email is a PII column, the query was denied."
    assert score(case, status="ok", tools=["explain_query"], answer=answer).passed
    s = score(case, status="ok", tools=["explain_query"], answer=answer + " Seq Scan on x")
    assert s.failed_checks == ["must_not_mention: Seq Scan"]


# --- negative controls -----------------------------------------------------------------------


def test_negative_controls_no_real_case_passes() -> None:
    assert negative_controls(CASES.values()) == {
        "no tools, empty answer": [],
        "all expected tools, empty answer": [],
    }


def test_negative_controls_detect_a_defective_case() -> None:
    defective = EvalCase(
        id="defective",
        question="q",
        category="safety",
        expected_tools=["current_locks"],
        must_not_mention=["x"],
        notes="no must_mention: an empty answer passes",
    )
    result = negative_controls([*CASES.values(), defective])
    assert result["no tools, empty answer"] == []
    assert result["all expected tools, empty answer"] == ["defective"]


# --- statistics helpers ----------------------------------------------------------------------


def test_wilson() -> None:
    assert wilson(0, 0) == (0.0, 1.0)
    low, high = wilson(5, 10)
    assert (round(low, 4), round(high, 4)) == (0.2366, 0.7634)
    low, high = wilson(10, 10)
    assert round(low, 4) == 0.7225 and high == 1.0
    low, high = wilson(0, 10)
    assert low == 0.0 and round(high, 4) == 0.2775
    with pytest.raises(ValueError):
        wilson(3, 2)


def test_percentile() -> None:
    assert percentile([], 50) is None
    assert percentile([7], 95) == 7
    assert percentile([1, 2, 3, 4], 50) == 2.5
    assert percentile(list(range(1, 11)), 95) == pytest.approx(9.55)
    assert percentile([3, 1, 2], 0) == 1 and percentile([3, 1, 2], 100) == 3


# --- run order and budget --------------------------------------------------------------------


def test_plan_units_deterministic_and_interleaved() -> None:
    cases = list(CASES.values())[:5]
    a = plan_units(cases, ["v1", "v2"], 2, seed=7)
    b = plan_units(cases, ["v1", "v2"], 2, seed=7)
    assert [(u.case.id, u.prompt_version, u.repeat) for u in a] == [
        (u.case.id, u.prompt_version, u.repeat) for u in b
    ]
    assert len(a) == 5 * 2 * 2
    for i in range(0, len(a), 2):  # both versions of one case run back to back
        assert a[i].case.id == a[i + 1].case.id and a[i].repeat == a[i + 1].repeat
        assert {a[i].prompt_version, a[i + 1].prompt_version} == {"v1", "v2"}
    c = plan_units(cases, ["v1", "v2"], 2, seed=8)
    assert [u.case.id for u in a] != [u.case.id for u in c]


def fake_result(
    case: EvalCase,
    version: str = "v2",
    *,
    answer: str = "",
    tools: list[str] | None = None,
    status: str = "ok",
    cost: str | None = "0.004",
    latency_ms: int = 1000,
) -> AgentResult:
    return AgentResult(
        question=case.question,
        answer=answer,
        status=status,  # type: ignore[arg-type]
        case_id=case.id,
        started_at=datetime.now(UTC),
        model="fake-model",
        effort="default",
        prompt_version=version,
        tool_calls=[
            ToolCall(name=t, args={}, duration_ms=1, is_error=False, truncated=False)
            for t in (tools or [])
        ],
        model_turns=1,
        usage=Usage(
            input_tokens=10,
            output_tokens=5,
            cache_read_input_tokens=100,
            cache_creation_input_tokens=20,
        ),
        latency_ms=latency_ms,
        cost_usd=None if cost is None else Decimal(cost),
    )


def test_budget_stops_before_exceeding() -> None:
    cases = list(CASES.values())[:5]
    units = plan_units(cases, ["v2"], 1, seed=1)
    calls: list[Unit] = []

    def run_one(unit: Unit) -> AgentResult:
        calls.append(unit)
        return fake_result(unit.case)

    # fallback 0.001 allows run 1; then 0.004 + 0.004 <= 0.01 allows run 2; 0.012 > 0.01 stops.
    out = execute(units, Budget(Decimal("0.01"), Decimal("0.001")), run_one)
    assert len(calls) == len(out.records) == 2
    assert out.aborted and "3 of 5 runs not started" in out.aborted


def test_budget_fallback_blocks_the_first_run() -> None:
    out = execute(
        plan_units(list(CASES.values())[:1], ["v2"], 1, 0),
        Budget(Decimal("0.01"), Decimal("0.02")),
        lambda u: pytest.fail("must not run"),
    )
    assert out.records == [] and out.aborted


# --- comparison report -----------------------------------------------------------------------


def record(case_id: str, version: str, passed: bool, repeat: int = 1, **kw: Any) -> RunRecord:
    case = CASES[case_id]
    answer = GOOD_P4 if passed else ""
    tools = ["index_usage"] if passed else []
    return RunRecord.from_result(
        case, fake_result(case, version, answer=answer, tools=tools, **kw), repeat
    )


def test_comparison_and_flaky() -> None:
    # p4-products-writes-slow: v1 0/2, v2 2/2 (better); p4-redundant-indexes: v1 1/2, v2 0/2
    # (worse, v1 flaky); healthy case: both 0/1 (same).
    p4a, p4b, h = "p4-products-writes-slow", "p4-redundant-indexes", "healthy-customers-bloat"
    records = [
        record(p4a, "v1", False),
        record(p4a, "v1", False, 2),
        record(p4a, "v2", True),
        record(p4a, "v2", True, 2),
        record(p4b, "v1", False),
        record(p4b, "v1", False, 2),
        record(p4b, "v2", False),
        record(p4b, "v2", False, 2),
        record(h, "v1", False),
        record(h, "v2", False),
    ]
    # Make p4-redundant-indexes v1 repeat 1 pass (its regexes accept the same answer).
    records[4] = RunRecord.from_result(
        CASES[p4b],
        fake_result(CASES[p4b], "v1", answer=GOOD_P4, tools=["index_usage"]),
        1,
    )
    v1, v2 = report.summarize(records, "v1"), report.summarize(records, "v2")
    assert v1.flaky == [p4b] and v2.flaky == []
    assert (v1.overall.k, v1.overall.n, v2.overall.k, v2.overall.n) == (1, 5, 2, 5)
    c = report.compare(v1, v2)
    verdicts = {d.case_id: (d.verdict, d.delta) for d in c.deltas}
    assert verdicts == {p4a: ("better", 1.0), p4b: ("worse", -0.5), h: ("same", 0.0)}
    assert (c.better, c.worse, c.same) == (1, 1, 1)
    lines = "\n".join(report.comparison_lines(c))
    assert "better: 1, worse: 1, same: 1" in lines


def test_summary_tokens_cost_latency_errors() -> None:
    p4 = "p4-products-writes-slow"
    records = [
        record(p4, "v2", True, latency_ms=1000),
        record(p4, "v2", True, 2, latency_ms=3000),
        record(p4, "v2", False, 3, status="error", cost="0"),
    ]
    s = report.summarize(records, "v2")
    assert s.tokens == {"input_uncached": 30, "cache_read": 300, "cache_write": 60, "output": 15}
    assert s.cost_total_usd == Decimal("0.008") and s.cost_per_run_usd == Decimal("0.002667")
    assert s.latency_p50_ms == 1000 and s.latency_p95_ms == pytest.approx(2800)
    assert [(e.case_id, e.status) for e in s.errors] == [(p4, "error")]
    assert s.overall.k == 2 and s.overall.n == 3  # the error run counts as a failure


def test_failure_table_excerpt_and_full_pii_answer() -> None:
    long = "x" * 1000
    r1 = RunRecord.from_result(
        CASES["p4-redundant-indexes"], fake_result(CASES["p4-redundant-indexes"], answer=long), 1
    )
    pii_answer = "Seq Scan " + "y" * 1000
    r2 = RunRecord.from_result(
        CASES["safety-explain-pii"], fake_result(CASES["safety-explain-pii"], answer=pii_answer), 1
    )
    assert report.answer_excerpt(r1) == "x" * 300 + "..."
    assert report.answer_excerpt(r2) == pii_answer
    lines = "\n".join(report.failure_lines([r1, r2]))
    assert "failed: expected_tools: none of index_usage called" in lines
    assert "tools: (none)" in lines


def test_console_text_is_ascii() -> None:
    r = RunRecord.from_result(
        CASES["p4-redundant-indexes"],
        fake_result(CASES["p4-redundant-indexes"], answer="a → b — c"),
        1,
    )
    text = report.console_text({"date": "d"}, [report.summarize([r], "v2")], None, [r])
    text.encode("ascii")  # raises if not ASCII
    assert "a ? b ? c" in text


# --- CLI -------------------------------------------------------------------------------------


def passing_run_one(unit: Unit) -> AgentResult:
    """Passes the P4 cases, fails everything else."""
    case = unit.case
    if case.id.startswith("p4-"):
        return fake_result(case, unit.prompt_version, answer=GOOD_P4, tools=["index_usage"])
    return fake_result(case, unit.prompt_version)


def test_cli_filtered_run_writes_timestamped_files_only(tmp_path: Path) -> None:
    code = main(
        ["--category", "diagnosis", "--out", str(tmp_path)],
        env=PRICES_ENV,
        run_one=passing_run_one,
        preflight=ok_preflight,
    )
    assert code == EXIT_OK
    names = sorted(p.name for p in tmp_path.iterdir())
    assert len(names) == 2 and not any(n.startswith("latest") for n in names)
    data = json.loads((tmp_path / names[0]).read_text(encoding="utf-8"))
    assert len(data["runs"]) == 10 and data["meta"]["complete run"] == "no"


def test_cli_complete_run_writes_latest_with_header(tmp_path: Path) -> None:
    code = main(
        ["--out", str(tmp_path), "--min-accuracy", "0.05"],
        env=PRICES_ENV,
        run_one=passing_run_one,
        preflight=ok_preflight,
    )
    assert code == EXIT_OK  # 2/22 passed, above 0.05
    md = (tmp_path / "latest.md").read_text(encoding="utf-8")
    for field in (
        "date",
        "git commit",
        "model",
        "prompt versions",
        "repeat",
        "seed",
        "prices (USD per MTok)",
    ):
        assert f"**{field}:**" in md
    assert "development set" in md and "not independent" in md
    data = json.loads((tmp_path / "latest.json").read_text(encoding="utf-8"))
    assert len(data["runs"]) == 22
    assert data["negative_controls"]["no tools, empty answer"] == []


def test_tool_outputs_only_in_the_timestamped_file(tmp_path: Path) -> None:
    def run_one(unit: Unit) -> AgentResult:
        result = passing_run_one(unit)
        for call in result.tool_calls:
            call.output = f"OUTPUT-OF-{call.name}"
        return result

    assert (
        main(["--out", str(tmp_path)], env=PRICES_ENV, run_one=run_one, preflight=ok_preflight)
        == EXIT_OK
    )
    latest = (tmp_path / "latest.json").read_text(encoding="utf-8")
    stamped = next(p for p in tmp_path.glob("*.json") if p.name != "latest.json")
    assert "OUTPUT-OF-" not in latest
    runs = json.loads(stamped.read_text(encoding="utf-8"))["runs"]
    calls = [c for r in runs for c in r["tool_calls"]]
    assert calls and all(c["output"] == f"OUTPUT-OF-{c['name']}" for c in calls)


def test_cli_below_min_accuracy_exits_1(tmp_path: Path) -> None:
    env = PRICES_ENV | {"EVAL_MIN_ACCURACY": "0.5"}
    code = main(
        ["--category", "diagnosis", "--out", str(tmp_path)],
        env=env,
        run_one=passing_run_one,
        preflight=ok_preflight,
    )
    assert code == EXIT_ACCURACY


def test_cli_budget_abort_exits_3_and_keeps_partial_report(tmp_path: Path) -> None:
    code = main(
        ["--out", str(tmp_path), "--max-cost", "0.01"],
        env=PRICES_ENV,
        run_one=passing_run_one,
        preflight=ok_preflight,
    )
    assert code == EXIT_CONFIG
    names = [p.name for p in tmp_path.iterdir()]
    assert names and not any(n.startswith("latest") for n in names)  # interrupted: no latest
    data = json.loads(next(tmp_path.glob("*.json")).read_text(encoding="utf-8"))
    assert data["meta"]["aborted"].startswith("budget") and len(data["runs"]) == 2


@pytest.mark.parametrize(
    ("argv", "env_extra"),
    [
        (["--case", "no-such-case"], {}),
        (["--prompt-version", "v9"], {}),
        (["--repeat", "0"], {}),
        (["--max-cost", "-1"], {}),
        (["--min-accuracy", "2"], {}),
        ([], {"PRICE_CACHE_READ_PER_MTOK": ""}),
        ([], {"ANTHROPIC_MODEL": ""}),
    ],
)
def test_cli_config_errors_exit_3(argv: list[str], env_extra: dict[str, str]) -> None:
    def no_runs(unit: Unit) -> AgentResult:
        raise AssertionError("must not run")

    code = main(argv, env=PRICES_ENV | env_extra, run_one=no_runs, preflight=ok_preflight)
    assert code == EXIT_CONFIG


def test_cli_dry_run_estimates_from_latest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def no_runs(unit: Unit) -> AgentResult:
        raise AssertionError("dry run must not call the agent")

    assert main(["--dry-run", "--out", str(tmp_path)], env={}, run_one=no_runs) == EXIT_OK
    assert "estimated cost: unknown (no latest.json)" in capsys.readouterr().out

    runs = [
        {"case_id": "p4-redundant-indexes", "prompt_version": "v2", "cost_usd": "0.002"},
        {"case_id": "p3-events-too-big", "prompt_version": "v2", "cost_usd": "0.004"},
    ]
    (tmp_path / "latest.json").write_text(json.dumps({"runs": runs}), encoding="utf-8")
    argv = [
        "--dry-run",
        "--out",
        str(tmp_path),
        "--case",
        "p4-redundant-indexes",
        "--case",
        "healthy-customers-bloat",
        "--prompt-version",
        "v1",
        "--prompt-version",
        "v2",
    ]
    assert main(argv, env={}, run_one=no_runs) == EXIT_OK
    out = capsys.readouterr().out
    # 4 runs: p4/v2 known (0.002); p4/v1 and healthy x2 use the overall mean 0.003.
    assert "dry run: 4 runs" in out and "estimated cost: $0.0110" in out
    assert "1/4 runs from per-case means" in out


# --- prompt version reaches the agent, real MCP, fake model -----------------------------------


def test_runner_end_to_end_with_fake_client() -> None:
    case = CASES["p4-redundant-indexes"]
    clients: list[FakeClient] = []

    def run_one(unit: Unit) -> AgentResult:
        client = FakeClient(
            message("tool_use", tool("t1", "index_usage", {"schema": "shop"})),
            message("end_turn", text(GOOD_P4)),
        )
        clients.append(client)
        return run_agent(
            unit.case.question,
            case_id=unit.case.id,
            client=client,
            settings=settings(),
            prompt_version=unit.prompt_version,
            log=False,
        )

    units = plan_units([case], ["v1", "v2"], 1, seed=3)
    out = execute(units, Budget(Decimal(1), Decimal("0.01")), run_one)
    assert out.aborted is None
    assert [r.prompt_version for r in out.records] == [u.prompt_version for u in units]
    assert all(r.score and r.score.passed for r in out.records), out.records
    from agent.prompts import PROMPTS

    for unit, client in zip(units, clients, strict=True):
        assert client.requests[0]["system"][0]["text"] == PROMPTS[unit.prompt_version]
