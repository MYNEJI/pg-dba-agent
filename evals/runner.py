"""Run the agent over eval cases: a deterministic run order, a cost budget, sequential runs.

Runs are never parallel and never retried: a failed or errored run is recorded as it is.
"""

from __future__ import annotations

import random
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from decimal import Decimal

from agent.loop import run_agent
from agent.models import AgentResult
from evals.models import EvalCase
from evals.scoring import RunRecord


@dataclass(frozen=True)
class Unit:
    """One planned run: a case, a prompt version, a repeat number (1-based)."""

    case: EvalCase
    prompt_version: str
    repeat: int


def plan_units(
    cases: Sequence[EvalCase], versions: Sequence[str], repeat: int, seed: int
) -> list[Unit]:
    """The run order. For each repeat the case order is shuffled; with several prompt
    versions, the versions of one case run back to back, in a shuffled order, so drift of
    the live database (growing counters, chaos sessions) does not favour one version."""
    rng = random.Random(seed)
    units: list[Unit] = []
    for r in range(1, repeat + 1):
        order = list(cases)
        rng.shuffle(order)
        for case in order:
            vs = list(versions)
            rng.shuffle(vs)
            units += [Unit(case, v, r) for v in vs]
    return units


@dataclass
class Budget:
    """Stop before a run that could take total cost over `max_cost`. The estimate for the
    next run is `fallback` until a run has been seen, then the most expensive run so far."""

    max_cost: Decimal
    fallback: Decimal
    spent: Decimal = Decimal(0)
    max_seen: Decimal | None = None

    def next_estimate(self) -> Decimal:
        return self.max_seen if self.max_seen is not None else self.fallback

    def allows_next(self) -> bool:
        return self.spent + self.next_estimate() <= self.max_cost

    def add(self, cost: Decimal | None) -> None:
        # A run without a cost (should not happen: prices are required) counts as fallback.
        cost = self.fallback if cost is None else cost
        self.spent += cost
        self.max_seen = cost if self.max_seen is None else max(self.max_seen, cost)


RunOne = Callable[[Unit], AgentResult]


def default_run_one(unit: Unit) -> AgentResult:
    """The real agent. Telemetry is written with the case id, as for every run."""
    return run_agent(
        unit.case.question, case_id=unit.case.id, prompt_version=unit.prompt_version, log=True
    )


@dataclass
class Execution:
    records: list[RunRecord] = field(default_factory=list)
    aborted: str | None = None  # why the run stopped early, None if all units ran


def execute(
    units: Sequence[Unit],
    budget: Budget,
    run_one: RunOne = default_run_one,
    progress: Callable[[int, int, Unit, RunRecord], None] | None = None,
) -> Execution:
    out = Execution()
    for i, unit in enumerate(units, 1):
        if not budget.allows_next():
            out.aborted = (
                f"budget: spent ${budget.spent:.6f}, next run estimated at "
                f"${budget.next_estimate():.6f}, --max-cost ${budget.max_cost}; "
                f"{len(units) - i + 1} of {len(units)} runs not started"
            )
            break
        record = RunRecord.from_result(unit.case, run_one(unit), unit.repeat)
        budget.add(record.cost_usd)
        out.records.append(record)
        if progress:
            progress(i, len(units), unit, record)
    return out
