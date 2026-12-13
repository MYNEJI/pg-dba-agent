"""`uv run --env-file .env python -m evals preflight [--wait SECONDS]`.

Runs the eval preflight (P1-P6 observable, as agent_ro) and retries until every check
passes or the wait is over. Needs only AGENT_RO_DATABASE_URL: no API key, no model, no
prices. Used by CI after `docker compose up --wait`, because chaos needs a moment before
P5 and P6 are observable.

Exit codes: 0 all checks pass, 2 still failing when the wait is over, 3 config error.
"""

from __future__ import annotations

import argparse
import time
from collections.abc import Callable, Mapping, Sequence

from evals import preflight as pf
from evals.report import ascii_safe

EXIT_OK, EXIT_PREFLIGHT, EXIT_CONFIG = 0, 2, 3
RETRY_INTERVAL_S = 5.0

Preflight = Callable[[str], list[pf.CheckResult]]


def main(
    argv: Sequence[str],
    env: Mapping[str, str],
    *,
    preflight: Preflight = pf.run_preflight,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    say: Callable[[str], None] = lambda t: print(ascii_safe(t), flush=True),
) -> int:
    p = argparse.ArgumentParser(prog="python -m evals preflight", description=__doc__)
    p.add_argument(
        "--wait",
        type=float,
        default=0,
        metavar="SECONDS",
        help="keep retrying for up to this long (default 0: one attempt)",
    )
    args = p.parse_args(argv)
    if args.wait < 0:
        say("config error: --wait must be >= 0")
        return EXIT_CONFIG
    url = (env.get("AGENT_RO_DATABASE_URL") or "").strip()
    if not url:
        say("config error: AGENT_RO_DATABASE_URL is not set (see .env.example)")
        return EXIT_CONFIG

    deadline = clock() + args.wait
    attempt = 0
    while True:
        attempt += 1
        results = preflight(url)
        failing = [r for r in results if not r.ok]
        remaining = deadline - clock()
        if not failing or remaining <= 0:
            break
        say(
            f"attempt {attempt}: not yet ({', '.join(f'{r.name}: {r.outcome}' for r in failing)}); "
            f"retrying, {remaining:.0f}s left"
        )
        sleep(min(RETRY_INTERVAL_S, remaining))

    say(f"preflight (as agent_ro), attempt {attempt}:")
    for r in results:
        say(f"  {'ok  ' if r.ok else 'FAIL'} {r.name}: {r.outcome}: {r.detail}")
    if failing:
        say(f"preflight failed after {args.wait:.0f}s. Reset the demo database: {pf.RESET_COMMAND}")
        return EXIT_PREFLIGHT
    return EXIT_OK
