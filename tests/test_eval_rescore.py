"""Offline re-scoring of stored eval results (evals/rescore.py, `python -m evals rescore`)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from evals.__main__ import main as cli
from evals.models import EvalCase
from evals.rescore import EXIT_CONFIG, EXIT_OK, rescore_run, summarize_flips

REPO = Path(__file__).resolve().parent.parent

CASE = EvalCase(
    id="c1",
    question="Anything wrong?",
    category="healthy",
    expected_tools=["index_usage"],
    must_mention=["no issue"],
    must_not_mention=["DROP INDEX"],
    notes="synthetic",
)


def run(answer: str, *, passed: bool | None, case_id: str = "c1", **kw: Any) -> dict[str, Any]:
    return {
        "case_id": case_id,
        "prompt_version": kw.get("version", "v2"),
        "repeat": kw.get("repeat", 1),
        "status": kw.get("status", "ok"),
        "answer": answer,
        "tool_calls": [{"name": t} for t in kw.get("tools", ["index_usage"])],
        "score": None if passed is None else {"passed": passed, "failed_checks": []},
    }


def write(path: Path, runs: list[dict[str, Any]]) -> Path:
    path.write_text(json.dumps({"meta": {}, "runs": runs}), encoding="utf-8")
    return path


def test_rescore_run_flips_and_reports_failed_checks() -> None:
    cases = {"c1": CASE}
    fixed = rescore_run(run("Found no issue.", passed=False), cases, "f")
    assert (fixed.recorded, fixed.new, fixed.flipped, fixed.failed_checks) == (
        False,
        True,
        True,
        [],
    )
    broken = rescore_run(run("No issue. DROP INDEX x;", passed=True), cases, "f")
    assert (broken.new, broken.flipped) == (False, True)
    assert broken.failed_checks == ["must_not_mention: DROP INDEX"]
    same = rescore_run(run("no issue", passed=True, tools=["table_stats"]), cases, "f")
    assert same.new is False and same.failed_checks == [
        "expected_tools: none of index_usage called"
    ]
    errored = rescore_run(run("no issue", passed=False, status="error"), cases, "f")
    assert errored.failed_checks == ["status: error"] and not errored.flipped


def test_unknown_case_and_missing_score_are_not_flips() -> None:
    gone = rescore_run(run("x", passed=True, case_id="removed"), {"c1": CASE}, "f")
    assert gone.new is None and not gone.flipped
    assert gone.failed_checks == ["case not in current cases.yaml"]
    unscored = rescore_run(run("no issue", passed=None), {"c1": CASE}, "f")
    assert unscored.recorded is None and unscored.new is True and not unscored.flipped


def test_summary_counts_flips_per_case_and_version() -> None:
    cases = {"c1": CASE}
    rows = [
        rescore_run(run("no issue", passed=False, repeat=1), cases, "a"),
        rescore_run(run("no issue", passed=True, repeat=2), cases, "a"),
        rescore_run(run("broken", passed=True, repeat=1, version="v1"), cases, "b"),
    ]
    by_key = {(s.case_id, s.prompt_version): s for s in summarize_flips(rows)}
    v2, v1 = by_key["c1", "v2"], by_key["c1", "v1"]
    assert (v2.runs, v2.recorded_pass, v2.new_pass, v2.fail_to_pass, v2.pass_to_fail) == (
        2,
        1,
        2,
        1,
        0,
    )
    assert (v1.runs, v1.recorded_pass, v1.new_pass, v1.fail_to_pass, v1.pass_to_fail) == (
        1,
        1,
        0,
        0,
        1,
    )


def _no_api(*_: Any, **__: Any) -> Any:
    raise AssertionError("rescore must not run the agent or the preflight")


def test_cli_rescore_is_offline_and_writes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    f1 = write(tmp_path / "one.json", [run("no issue", passed=False)])
    f2 = write(tmp_path / "two.json", [run("DROP INDEX y", passed=True, version="v1")])
    before = sorted(tmp_path.iterdir())
    code = cli(
        ["rescore", str(f1), str(f2)],
        env={},  # no API key, no database URL
        run_one=_no_api,
        preflight=_no_api,
        cases=[CASE],
    )
    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert sorted(tmp_path.iterdir()) == before
    assert "c1 v2 r1: FAIL -> PASS  FLIP" in out
    assert "c1 v1 r1: PASS -> FAIL  FLIP" in out
    assert "failed: must_mention: no issue" in out
    assert "c1 | v1 | 1 | 1 | 0 | 0 | 1" in out
    assert "one.json: 1 runs, recorded pass 0, now pass 1, FAIL->PASS 1, PASS->FAIL 0" in out


@pytest.mark.parametrize("content", ["not json", json.dumps({"meta": {}}), json.dumps([1])])
def test_cli_rescore_rejects_bad_files(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str
) -> None:
    bad = tmp_path / "bad.json"
    bad.write_text(content, encoding="utf-8")
    assert cli(["rescore", str(bad)], env={}, run_one=_no_api, cases=[CASE]) == EXIT_CONFIG
    assert "config error" in capsys.readouterr().out


def test_cli_rescore_missing_file(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code = cli(["rescore", str(tmp_path / "nope.json")], env={}, run_one=_no_api, cases=[CASE])
    assert code == EXIT_CONFIG


def test_stored_passes_rescore_under_current_cases(capsys: pytest.CaptureFixture[str]) -> None:
    """The committed dev passes stay readable by the current scorer (real cases.yaml)."""
    files = [REPO / "docs/evals/first-pass-v2.json", REPO / "docs/evals/second-pass-v1-vs-v2.json"]
    code = cli(["rescore", *map(str, files)], env={}, run_one=_no_api, preflight=_no_api)
    out = capsys.readouterr().out
    assert code == EXIT_OK
    assert "case not in current cases.yaml" not in out
    assert "first-pass-v2.json: 21 runs" in out
    assert "second-pass-v1-vs-v2.json: 132 runs" in out
