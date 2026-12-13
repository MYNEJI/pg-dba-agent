"""`python -m evals preflight --wait N` (evals/preflight_cli.py)."""

from __future__ import annotations

from typing import Any

import pytest

from evals import preflight as pf
from evals.__main__ import main as cli
from evals.preflight_cli import EXIT_CONFIG, EXIT_OK, EXIT_PREFLIGHT
from tests.conftest import database_url

URL = "postgresql://agent_ro:x@127.0.0.1:1/shop"
OK = pf.CheckResult("P5 blocker", "ok", "blocked by chaos-blocker")
NOT_YET = pf.CheckResult("P5 blocker", "not present", "no blocked session")
P1 = pf.CheckResult("P1 index", "ok", "no index")


class Clock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _no_api(*_: Any, **__: Any) -> Any:
    raise AssertionError("preflight must not run the agent")


def run(argv: list[str], env: dict[str, str], results: list[list[pf.CheckResult]], clock: Clock):
    calls: list[str] = []

    def fake(url: str) -> list[pf.CheckResult]:
        calls.append(url)
        return results[min(len(calls), len(results)) - 1]

    from evals import preflight_cli

    lines: list[str] = []
    code = preflight_cli.main(
        argv, env, preflight=fake, sleep=clock.sleep, clock=clock.time, say=lines.append
    )
    return code, calls, lines


def test_passes_after_retries_without_api_key() -> None:
    clock = Clock()
    env = {"AGENT_RO_DATABASE_URL": URL}  # no ANTHROPIC_API_KEY, no model, no prices
    code, calls, lines = run(["--wait", "60"], env, [[P1, NOT_YET], [P1, NOT_YET], [P1, OK]], clock)
    assert code == EXIT_OK
    assert calls == [URL, URL, URL]
    assert clock.sleeps == [5.0, 5.0]
    assert lines[0].startswith("attempt 1: not yet (P5 blocker: not present)")
    assert "  ok   P5 blocker: ok: blocked by chaos-blocker" in lines


def test_timeout_exits_2_and_never_sleeps_past_the_wait() -> None:
    clock = Clock()
    code, calls, lines = run(["--wait", "12"], {"AGENT_RO_DATABASE_URL": URL}, [[NOT_YET]], clock)
    assert code == EXIT_PREFLIGHT
    assert clock.now == 12 and clock.sleeps == [5.0, 5.0, 2.0]
    assert len(calls) == 4
    assert any(line.startswith("  FAIL P5 blocker") for line in lines)
    assert pf.RESET_COMMAND in lines[-1]


def test_no_wait_is_one_attempt() -> None:
    clock = Clock()
    code, calls, _ = run([], {"AGENT_RO_DATABASE_URL": URL}, [[NOT_YET]], clock)
    assert code == EXIT_PREFLIGHT and len(calls) == 1 and clock.sleeps == []


@pytest.mark.parametrize(
    ("argv", "env"),
    [
        ([], {}),
        ([], {"AGENT_RO_DATABASE_URL": "  "}),
        (["--wait", "-1"], {"AGENT_RO_DATABASE_URL": URL}),
    ],
)
def test_config_errors_exit_3(argv: list[str], env: dict[str, str]) -> None:
    code, calls, _ = run(argv, env, [[OK]], Clock())
    assert code == EXIT_CONFIG and calls == []


def test_cli_dispatch_uses_only_the_url(capsys: pytest.CaptureFixture[str]) -> None:
    seen: list[str] = []

    def fake(url: str) -> list[pf.CheckResult]:
        seen.append(url)
        return [OK]

    code = cli(["preflight"], env={"AGENT_RO_DATABASE_URL": URL}, preflight=fake, run_one=_no_api)
    assert code == EXIT_OK and seen == [URL]
    assert "preflight (as agent_ro), attempt 1:" in capsys.readouterr().out


def test_real_database_preflight_passes() -> None:
    """Against the running compose database, with only the agent_ro URL in the env."""
    env = {"AGENT_RO_DATABASE_URL": database_url("AGENT_RO_DATABASE_URL")}
    assert cli(["preflight", "--wait", "60"], env=env, run_one=_no_api) == EXIT_OK
