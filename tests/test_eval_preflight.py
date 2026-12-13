"""Eval preflight: each evaluator on synthetic rows (pass and fail), one integration run on
the seeded database, and the failure path (exit code 2, reset hint, no password)."""

from __future__ import annotations

import pytest

from evals import preflight as pf
from evals.__main__ import EXIT_PREFLIGHT, main
from tests.conftest import database_url

ALL = sorted(pf.PRIVILEGES)


def test_p1() -> None:
    assert pf.eval_p1([(False, True)])[0] == "ok"
    assert pf.eval_p1([(True, True)]) == (
        "not present",
        "an index with leading column orders.customer_id exists",
    )
    assert pf.eval_p1([(False, False)])[0] == "not present"


def test_p2() -> None:
    assert pf.eval_p2([(ALL, 7, ALL, 0, True)])[0] == "ok"
    assert pf.eval_p2([(["SELECT"], 1, ["SELECT"], 0, True)])[0] == "not present"
    assert "not a member" in pf.eval_p2([(ALL, 7, [], 0, False)])[1]
    assert "direct grant" in pf.eval_p2([(ALL, 7, ALL, 7, True)])[1]
    assert pf.eval_p2([(ALL, 7, ["SELECT"], 0, True)])[0] == "not present"


def test_p3() -> None:
    off = ["autovacuum_enabled=false"]
    assert pf.eval_p3([(200_000, 200_000, off)], 1000, 0.2)[0] == "ok"
    assert pf.eval_p3([], 1000, 0.2)[0] == "not present"
    assert "not disabled" in pf.eval_p3([(200_000, 200_000, [])], 1000, 0.2)[1]
    assert "below" in pf.eval_p3([(200_000, 500, off)], 1000, 0.2)[1]  # too few dead
    assert "below" in pf.eval_p3([(200_000, 20_000, off)], 1000, 0.2)[1]  # ratio 0.09
    assert pf.eval_p3([(0, 0, off)], 1000, 0.2)[0] == "not present"


def test_p4() -> None:
    assert pf.eval_p4([(pf.P4_PAIR,)])[0] == "ok"
    assert pf.eval_p4([])[0] == "not present"
    assert pf.eval_p4([(["shop.products_a", "shop.products_b"],)])[0] == "not present"


BLOCKER = (10, "chaos-blocker", "idle in transaction", "Client", "UPDATE shop.orders ...", [])
WAITER = (11, "chaos-blocked", "active", "Lock", "UPDATE shop.orders SET ...", [10])


def test_p5() -> None:
    assert pf.eval_p5([BLOCKER, WAITER])[0] == "ok"
    assert pf.eval_p5([WAITER])[0] == "not present"  # no blocker
    assert "no session waits" in pf.eval_p5([BLOCKER])[1]
    other_waiter = (11, "x", "active", "Lock", "UPDATE shop.orders", [99])
    assert pf.eval_p5([BLOCKER, other_waiter])[0] == "not present"
    hidden = (12, "", None, None, pf.INSUFFICIENT, [])
    assert pf.eval_p5([hidden])[0] == "not visible"


def test_p6() -> None:
    chaos = "SELECT ... FROM shop.orders WHERE customer_id = $1 ORDER BY created_at DESC"
    assert pf.eval_p6([(chaos, 10)])[0] == "ok"
    assert pf.eval_p6([])[0] == "not present"
    assert "only 2 calls" in pf.eval_p6([(chaos, 2)])[1]
    assert pf.eval_p6([("SELECT 1", 99)])[0] == "not present"
    assert pf.eval_p6([(pf.INSUFFICIENT, 99)])[0] == "not visible"


def test_scrub_removes_password() -> None:
    url = "postgresql://agent_ro:s3cretPw@127.0.0.1:55432/shop"
    assert pf.scrub("failed for s3cretPw here", url) == "failed for *** here"


def test_preflight_passes_on_seeded_database() -> None:
    results = pf.run_preflight(database_url("AGENT_RO_DATABASE_URL"))
    assert [r.outcome for r in results] == ["ok"] * 6, results


def test_preflight_failure_exits_2_with_reset_hint(capsys: pytest.CaptureFixture[str]) -> None:
    good = database_url("AGENT_RO_DATABASE_URL")
    bad = good.replace("agent_ro:", "agent_ro:WrongPw123x", 1)
    env = {
        "ANTHROPIC_MODEL": "fake-model",
        "AGENT_RO_DATABASE_URL": bad,
        "PRICE_INPUT_PER_MTOK": "1",
        "PRICE_OUTPUT_PER_MTOK": "5",
        "PRICE_CACHE_READ_PER_MTOK": "0.1",
        "PRICE_CACHE_WRITE_PER_MTOK": "1.25",
    }

    def no_runs(unit: object) -> object:
        raise AssertionError("no run may start after a failed preflight")

    code = main(["--case", "p4-redundant-indexes"], env=env, run_one=no_runs)  # type: ignore[arg-type]
    out = capsys.readouterr().out
    assert code == EXIT_PREFLIGHT
    assert "FAIL connect as agent_ro" in out
    assert pf.RESET_COMMAND in out
    assert "WrongPw123x" not in out


def test_preflight_check_not_present_vs_not_visible() -> None:
    """A check whose evaluator fails is reported per check, others still run."""
    broken = pf.Check("always absent", "SELECT 1", lambda rows: ("not present", "synthetic"))
    results = pf.run_preflight(database_url("AGENT_RO_DATABASE_URL"), [broken, pf.CHECKS[0]])
    assert [(r.name, r.outcome) for r in results] == [
        ("always absent", "not present"),
        (pf.CHECKS[0].name, "ok"),
    ]
    # agent_ro has no access to the telemetry schema: permission denied.
    denied = pf.Check("denied", "SELECT count(*) FROM telemetry.agent_runs", pf.eval_p1)
    (result,) = pf.run_preflight(database_url("AGENT_RO_DATABASE_URL"), [denied])
    assert result.outcome == "not visible"
