"""Eval runner CLI: `uv run --env-file .env python -m evals [options]`.

`uv run python -m evals rescore FILE [FILE...]` re-scores stored result files offline
under the current cases.yaml (evals/rescore.py); it needs no .env and calls nothing.
`uv run --env-file .env python -m evals preflight [--wait SECONDS]` only checks that the
seeded problems are observable (evals/preflight_cli.py); it needs no API key.

Exit codes: 0 ok, 1 pass rate below --min-accuracy, 2 preflight failed, 3 config error or
budget exceeded. Console output is ASCII only; result files are UTF-8.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from agent.config import ConfigError, load_settings
from agent.prompts import DEFAULT_PROMPT_VERSION, PROMPTS
from evals import preflight as pf
from evals import preflight_cli, rescore
from evals.models import EVALS_DIR, Category, EvalCase, load_cases
from evals.report import (
    NOTES,
    Comparison,
    ascii_safe,
    compare,
    console_text,
    markdown,
    summarize,
)
from evals.runner import Budget, RunOne, Unit, default_run_one, execute, plan_units
from evals.scoring import RunRecord, negative_controls

DEFAULT_OUT = EVALS_DIR / "results"
DEFAULT_SEED = 20261213
DEFAULT_MAX_COST = Decimal("1.00")
DEFAULT_FALLBACK_COST = Decimal("0.01")

EXIT_OK, EXIT_ACCURACY, EXIT_PREFLIGHT, EXIT_CONFIG = 0, 1, 2, 3

Preflight = Callable[[str], list[pf.CheckResult]]


class UsageError(Exception):
    """Bad arguments or settings: exit code 3."""


def say(text: str = "") -> None:
    print(ascii_safe(text), flush=True)


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(prog="python -m evals", description=__doc__)
    p.add_argument(
        "--case", action="append", default=[], metavar="ID", help="run only this case (repeatable)"
    )
    p.add_argument("--category", choices=[c.value for c in Category], help="run only this category")
    p.add_argument("--repeat", type=int, default=1, help="runs per case and version")
    p.add_argument(
        "--prompt-version",
        action="append",
        default=[],
        dest="versions",
        metavar="VERSION",
        help=f"prompt version ({', '.join(PROMPTS)}); twice = comparison mode",
    )
    p.add_argument(
        "--max-cost",
        default=str(DEFAULT_MAX_COST),
        metavar="USD",
        help="stop before total cost could exceed this (default 1.00)",
    )
    p.add_argument(
        "--min-accuracy",
        default=None,
        metavar="RATE",
        help="exit 1 if a version's pass rate is below this (0..1); default from EVAL_MIN_ACCURACY",
    )
    p.add_argument("--out", type=Path, default=DEFAULT_OUT, help="result directory")
    p.add_argument("--seed", type=int, default=DEFAULT_SEED, help="run order seed")
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="print the number of runs and an estimated cost; no API calls",
    )
    return p.parse_args(argv)


def _decimal(value: str | None, name: str) -> Decimal | None:
    if value is None or not value.strip():
        return None
    try:
        return Decimal(value.strip())
    except InvalidOperation as exc:
        raise UsageError(f"{name} must be a number, got {value!r}") from exc


def select_cases(cases: Sequence[EvalCase], ids: Sequence[str], category: str | None) -> list:
    known = {c.id for c in cases}
    if unknown := [i for i in ids if i not in known]:
        raise UsageError(f"unknown case id(s): {', '.join(unknown)}")
    chosen = [c for c in cases if not ids or c.id in ids]
    if category:
        chosen = [c for c in chosen if c.category.value == category]
    if not chosen:
        raise UsageError("no cases selected")
    return chosen


def check_versions(versions: Sequence[str]) -> list[str]:
    versions = list(dict.fromkeys(versions or [DEFAULT_PROMPT_VERSION]))
    if unknown := [v for v in versions if v not in PROMPTS]:
        raise UsageError(f"unknown prompt version(s): {', '.join(unknown)}")
    if len(versions) > 2:
        raise UsageError("at most two prompt versions (comparison mode)")
    return versions


def estimate_cost(units: Sequence[Unit], latest: Path) -> tuple[Decimal | None, str]:
    """Estimated cost of `units` from a previous complete run (latest.json): the mean cost
    per (case, version) where known, else the overall mean. None when there is no data."""
    if not latest.exists():
        return None, f"no {latest.name}"
    runs = json.loads(latest.read_text(encoding="utf-8")).get("runs", [])
    costs: dict[tuple[str, str], list[Decimal]] = {}
    for r in runs:
        if r.get("cost_usd") is not None:
            costs.setdefault((r["case_id"], r["prompt_version"]), []).append(
                Decimal(str(r["cost_usd"]))
            )
    every = [c for cs in costs.values() for c in cs]
    if not every:
        return None, f"no costs in {latest.name}"
    overall = Decimal(str(statistics.fmean(every)))
    total = Decimal(0)
    exact = 0
    for u in units:
        known = costs.get((u.case.id, u.prompt_version))
        if known:
            exact += 1
        total += Decimal(str(statistics.fmean(known))) if known else overall
    basis = f"{latest.name}: {exact}/{len(units)} runs from per-case means, rest overall mean"
    return total.quantize(Decimal("0.0001")), basis


def git_commit() -> str:
    try:
        sha = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
        dirty = subprocess.run(
            ["git", "status", "--porcelain"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"
    return f"{sha}{' (uncommitted changes)' if dirty else ''}"


def runs_json(records: Sequence[RunRecord], *, tool_outputs: bool) -> list[dict[str, Any]]:
    """Runs for a result file. ToolCall.output is excluded from model dumps; it is added
    back only for the timestamped file (failure analysis), never for latest.json."""
    runs = []
    for record in records:
        data = record.model_dump(mode="json")
        if tool_outputs:
            for dumped, call in zip(data["tool_calls"], record.tool_calls, strict=True):
                dumped["output"] = call.output
        runs.append(data)
    return runs


def write_results(
    out: Path,
    stamp: str,
    label: str,
    payload: dict[str, Any],
    records: Sequence[RunRecord],
    md: str,
    *,
    latest: bool,
) -> list[Path]:
    out.mkdir(parents=True, exist_ok=True)
    files = [(f"{stamp}-{label}", True)] + ([("latest", False)] if latest else [])
    written = []
    for name, with_outputs in files:
        data = payload | {"runs": runs_json(records, tool_outputs=with_outputs)}
        text = json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n"
        for suffix, content in ((".json", text), (".md", md + "\n")):
            path = out / f"{name}{suffix}"
            path.write_text(content, encoding="utf-8", newline="\n")
            written.append(path)
    return written


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    run_one: RunOne = default_run_one,
    preflight: Preflight = pf.run_preflight,
    cases: Sequence[EvalCase] | None = None,
) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["rescore"]:
        return rescore.main(argv[1:], cases=cases)
    if argv[:1] == ["preflight"]:
        return preflight_cli.main(argv[1:], os.environ if env is None else env, preflight=preflight)
    env = os.environ if env is None else env
    args = parse_args(argv)
    try:
        all_cases = list(cases) if cases is not None else load_cases()
        chosen = select_cases(all_cases, args.case, args.category)
        versions = check_versions(args.versions)
        if args.repeat < 1:
            raise UsageError("--repeat must be >= 1")
        max_cost = _decimal(args.max_cost, "--max-cost")
        if max_cost is None or max_cost <= 0:
            raise UsageError("--max-cost must be positive")
        min_acc = _decimal(
            args.min_accuracy if args.min_accuracy is not None else env.get("EVAL_MIN_ACCURACY"),
            "--min-accuracy / EVAL_MIN_ACCURACY",
        )
        if min_acc is not None and not 0 <= min_acc <= 1:
            raise UsageError("--min-accuracy must be between 0 and 1")
        fallback = _decimal(env.get("EVAL_RUN_COST_FALLBACK_USD"), "EVAL_RUN_COST_FALLBACK_USD")
        fallback = DEFAULT_FALLBACK_COST if fallback is None else fallback
    except (UsageError, ValueError) as exc:
        say(f"config error: {exc}")
        return EXIT_CONFIG

    units = plan_units(chosen, versions, args.repeat, args.seed)
    complete = not args.case and not args.category

    controls = negative_controls(all_cases)
    for name, passing in controls.items():
        verdict = "ok, no case passes" if not passing else f"DEFECTIVE: {', '.join(passing)}"
        say(f"negative control ({name}): {verdict}")

    if args.dry_run:
        estimate, basis = estimate_cost(units, args.out / "latest.json")
        say(
            f"dry run: {len(units)} runs ({len(chosen)} cases x {len(versions)} version(s) "
            f"x {args.repeat} repeat(s)), seed {args.seed}"
        )
        if estimate is None:
            say(f"estimated cost: unknown ({basis})")
        else:
            fits = "within" if estimate <= max_cost else "OVER"
            say(f"estimated cost: ${estimate} ({basis}); {fits} --max-cost ${max_cost}")
        return EXIT_OK

    try:
        settings = load_settings(env)
    except ConfigError as exc:
        say(f"config error: {exc}")
        return EXIT_CONFIG
    prices = settings.prices
    if None in (prices.input, prices.output, prices.cache_read, prices.cache_write):
        say(
            "config error: all four PRICE_*_PER_MTOK settings are required (the budget "
            "guard needs the cost of every run)"
        )
        return EXIT_CONFIG

    say("preflight (as agent_ro):")
    results = preflight(settings.agent_ro_url)
    for r in results:
        say(f"  {'ok  ' if r.ok else 'FAIL'} {r.name}: {r.outcome}: {r.detail}")
    if not all(r.ok for r in results):
        say("preflight failed: the seeded problems are not all observable.")
        say(f"Reset the demo database, then run the eval again: {pf.RESET_COMMAND}")
        return EXIT_PREFLIGHT

    say(
        f"seed {args.seed}; {len(units)} runs, sequential; budget ${max_cost} "
        f"(first-run estimate ${fallback})"
    )

    def progress(i: int, n: int, unit: Unit, rec: RunRecord) -> None:
        verdict = "PASS" if rec.score and rec.score.passed else "FAIL"
        cost = "-" if rec.cost_usd is None else f"${rec.cost_usd:.6f}"
        say(
            f"[{i}/{n}] {unit.case.id} {unit.prompt_version} r{unit.repeat}: {verdict} "
            f"{rec.status} {rec.latency_ms / 1000:.1f}s {cost}"
        )

    started = datetime.now(UTC)
    execution = execute(units, Budget(max_cost, fallback), run_one, progress)
    records = execution.records

    summaries = [summarize(records, v) for v in versions]
    comparison: Comparison | None = (
        compare(summaries[0], summaries[1]) if len(versions) == 2 else None
    )
    complete = complete and execution.aborted is None
    meta: dict[str, Any] = {
        "date": started.strftime("%Y-%m-%d %H:%M UTC"),
        "git commit": git_commit(),
        "model": settings.model,
        "effort": settings.effort_label,
        "prompt versions": ", ".join(versions),
        "repeat": args.repeat,
        "seed": args.seed,
        "cases": f"{len(chosen)} of {len(all_cases)}"
        + (" (filtered by --case/--category)" if args.case or args.category else ""),
        "runs": f"{len(records)} of {len(units)}",
        "prices (USD per MTok)": f"input {prices.input}, output {prices.output}, "
        f"cache read {prices.cache_read}, cache write {prices.cache_write}",
        "max cost": f"${max_cost}",
        "complete run": "yes" if complete else "no",
        "aborted": execution.aborted or "no",
        "notes": NOTES,
    }
    payload = {
        "meta": meta,
        "preflight": [r.__dict__ for r in results],
        "negative_controls": controls,
        "summaries": [s.model_dump(mode="json") for s in summaries],
        "comparison": comparison.model_dump(mode="json") if comparison else None,
    }
    say()
    say(console_text(meta, summaries, comparison, records))
    md = markdown(meta, summaries, comparison, records, all_cases)
    stamp = started.strftime("%Y%m%dT%H%M%SZ")
    label = "-vs-".join(versions)
    for path in write_results(args.out, stamp, label, payload, records, md, latest=complete):
        say(f"wrote {path}")

    if execution.aborted:
        say(f"ABORTED: {execution.aborted}")
        return EXIT_CONFIG
    if min_acc is not None:
        low = [s for s in summaries if Decimal(str(s.overall.value)) < min_acc]
        if low:
            for s in low:
                say(
                    f"pass rate of {s.prompt_version} {s.overall.value:.2%} is below "
                    f"--min-accuracy {min_acc}"
                )
            return EXIT_ACCURACY
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
