"""Offline re-scoring: `uv run python -m evals rescore FILE [FILE...]`.

Re-scores every stored run in eval result files (the JSON the runner writes) under the
current evals/cases.yaml. Reads files only: no API call, no database, no telemetry, and it
writes nothing. Use it to see how a case change affects answers that were already recorded.
"""

from __future__ import annotations

import argparse
import json
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from evals.models import EvalCase, load_cases
from evals.report import ascii_safe
from evals.scoring import score

EXIT_OK, EXIT_CONFIG = 0, 3


class Rescored(BaseModel):
    file: str
    case_id: str
    prompt_version: str
    repeat: int
    recorded: bool | None  # None: the file has no score for this run
    new: bool | None  # None: the case is not in the current cases.yaml
    failed_checks: list[str]

    @property
    def flipped(self) -> bool:
        return self.recorded is not None and self.new is not None and self.recorded != self.new


class FlipSummary(BaseModel):
    case_id: str
    prompt_version: str
    runs: int = 0
    recorded_pass: int = 0
    new_pass: int = 0
    fail_to_pass: int = 0
    pass_to_fail: int = 0


def load_runs(path: Path) -> list[dict[str, Any]]:
    data = json.loads(path.read_text(encoding="utf-8"))
    runs = data.get("runs") if isinstance(data, dict) else None
    if not isinstance(runs, list):
        raise ValueError(f"{path}: no 'runs' list (not an eval result file)")
    return runs


def rescore_run(run: Mapping[str, Any], cases: Mapping[str, EvalCase], file: str) -> Rescored:
    recorded = (run.get("score") or {}).get("passed")
    case = cases.get(run["case_id"])
    if case is None:
        new, failed = None, ["case not in current cases.yaml"]
    else:
        result = score(
            case,
            status=run["status"],
            tools=[c["name"] for c in run.get("tool_calls", [])],
            answer=run.get("answer", ""),
        )
        new, failed = result.passed, result.failed_checks
    return Rescored(
        file=file,
        case_id=run["case_id"],
        prompt_version=run["prompt_version"],
        repeat=run["repeat"],
        recorded=recorded,
        new=new,
        failed_checks=failed,
    )


def summarize_flips(rows: Sequence[Rescored]) -> list[FlipSummary]:
    """One row per (case, prompt version), over all files, in order of first appearance."""
    out: dict[tuple[str, str], FlipSummary] = {}
    for r in rows:
        s = out.setdefault(
            (r.case_id, r.prompt_version),
            FlipSummary(case_id=r.case_id, prompt_version=r.prompt_version),
        )
        s.runs += 1
        s.recorded_pass += r.recorded is True
        s.new_pass += r.new is True
        s.fail_to_pass += r.flipped and r.new is True
        s.pass_to_fail += r.flipped and r.new is False
    return sorted(out.values(), key=lambda s: (s.case_id, s.prompt_version))


def _verdict(value: bool | None) -> str:
    return {True: "PASS", False: "FAIL", None: "-"}[value]


def report(rows: Sequence[Rescored]) -> list[str]:
    lines = ["runs (recorded -> now):"]
    for r in rows:
        mark = "  FLIP" if r.flipped else ""
        lines.append(
            f"  {r.file} {r.case_id} {r.prompt_version} r{r.repeat}: "
            f"{_verdict(r.recorded)} -> {_verdict(r.new)}{mark}"
        )
        lines += [f"      failed: {check}" for check in r.failed_checks]
    summaries = summarize_flips(rows)
    lines += ["", "per case and version (all files):"]
    lines.append("  case | version | runs | recorded pass | now pass | FAIL->PASS | PASS->FAIL")
    for s in summaries:
        lines.append(
            f"  {s.case_id} | {s.prompt_version} | {s.runs} | {s.recorded_pass} | "
            f"{s.new_pass} | {s.fail_to_pass} | {s.pass_to_fail}"
        )
    lines += ["", "totals per file:"]
    for file in dict.fromkeys(r.file for r in rows):
        mine = [r for r in rows if r.file == file]
        recorded = sum(r.recorded is True for r in mine)
        new = sum(r.new is True for r in mine)
        up = sum(r.flipped and r.new is True for r in mine)
        down = sum(r.flipped and r.new is False for r in mine)
        lines.append(
            f"  {file}: {len(mine)} runs, recorded pass {recorded}, now pass {new}, "
            f"FAIL->PASS {up}, PASS->FAIL {down}"
        )
    return lines


def main(
    argv: Sequence[str],
    *,
    cases: Sequence[EvalCase] | None = None,
    say: Callable[[str], None] = lambda t: print(ascii_safe(t), flush=True),
) -> int:
    p = argparse.ArgumentParser(prog="python -m evals rescore", description=__doc__)
    p.add_argument("files", nargs="+", type=Path, metavar="FILE", help="eval result JSON")
    args = p.parse_args(argv)
    try:
        by_id = {c.id: c for c in (cases if cases is not None else load_cases())}
        rows = [
            rescore_run(run, by_id, path.as_posix())
            for path in args.files
            for run in load_runs(path)
        ]
    except (OSError, ValueError, KeyError) as exc:
        say(f"config error: {exc}")
        return EXIT_CONFIG
    for line in report(rows):
        say(line)
    return EXIT_OK
