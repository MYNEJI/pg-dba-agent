"""Preflight: before any API call, check that the seeded problems P1-P6 are observable.

Runs as agent_ro (AGENT_RO_DATABASE_URL), read-only: if agent_ro cannot see a problem, the
agent cannot either. Each check is one fixed SQL query plus a pure evaluator over its rows,
so the evaluators are unit-tested with synthetic rows. The SQL mirrors tests/test_seed.py
(duplicated on purpose: the runner does not import from tests/).

Outcomes are kept apart: "not present" (the problem is not in the database: reset it) and
"not visible" (it may be there, but agent_ro cannot see it: a permission problem).
The runner never resets the database itself.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import urlsplit

import psycopg
from psycopg import errors

from agent.redact import first_line
from mcp_server import config as mcp_config

Outcome = Literal["ok", "not present", "not visible", "error"]
Rows = Sequence[tuple[Any, ...]]

RESET_COMMAND = "docker compose down -v; docker compose up -d --build --wait"
INSUFFICIENT = "<insufficient privilege>"
PRIVILEGES = ["SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"]


@dataclass(frozen=True)
class CheckResult:
    name: str
    outcome: Outcome
    detail: str

    @property
    def ok(self) -> bool:
        return self.outcome == "ok"


def _ok(detail: str) -> tuple[Outcome, str]:
    return "ok", detail


def _absent(detail: str) -> tuple[Outcome, str]:
    return "not present", detail


def _hidden(detail: str) -> tuple[Outcome, str]:
    return "not visible", detail


# --- P1: no index on shop.orders (customer_id) -----------------------------------------------

P1_SQL = """
SELECT
  EXISTS (SELECT 1 FROM pg_index i
          JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
          WHERE i.indrelid = 'shop.orders'::regclass AND a.attname = 'customer_id')
    AS has_index,
  EXISTS (SELECT 1 FROM pg_constraint c
          JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY (c.conkey)
          WHERE c.conrelid = 'shop.orders'::regclass AND c.contype = 'f'
            AND a.attname = 'customer_id')
    AS has_fk
"""


def eval_p1(rows: Rows) -> tuple[Outcome, str]:
    ((has_index, has_fk),) = rows
    if has_index:
        return _absent("an index with leading column orders.customer_id exists")
    if not has_fk:
        return _absent("the foreign key on orders.customer_id is missing (schema changed?)")
    return _ok("no index on orders.customer_id (foreign key present)")


# --- P2: analyst has ALL on customers; bi_user inherits it via analyst ------------------------

P2_SQL = """
SELECT
  ARRAY(SELECT p FROM unnest(%(privs)s::text[]) AS p
        WHERE has_table_privilege('analyst', 'shop.customers', p) ORDER BY p) AS analyst_privs,
  (SELECT count(*) FROM pg_class c, aclexplode(c.relacl) acl
   WHERE c.oid = 'shop.customers'::regclass AND acl.grantee = 'analyst'::regrole)
    AS analyst_direct,
  ARRAY(SELECT p FROM unnest(%(privs)s::text[]) AS p
        WHERE has_table_privilege('bi_user', 'shop.customers', p) ORDER BY p) AS bi_privs,
  (SELECT count(*) FROM pg_class c, aclexplode(c.relacl) acl
   WHERE c.oid = 'shop.customers'::regclass AND acl.grantee = 'bi_user'::regrole)
    AS bi_direct,
  pg_has_role('bi_user', 'analyst', 'MEMBER') AS bi_member_of_analyst
"""


def eval_p2(rows: Rows) -> tuple[Outcome, str]:
    ((analyst_privs, analyst_direct, bi_privs, bi_direct, member),) = rows
    everything = sorted(PRIVILEGES)
    if sorted(analyst_privs) != everything:
        return _absent(f"analyst has {sorted(analyst_privs)} on shop.customers, not all")
    if analyst_direct != len(PRIVILEGES):
        return _absent(f"analyst has {analyst_direct} direct ACL entries, expected 7")
    if not member:
        return _absent("bi_user is not a member of analyst")
    if bi_direct:
        return _absent("bi_user has a direct grant on shop.customers (should be inherited only)")
    if sorted(bi_privs) != everything:
        return _absent(f"bi_user has {sorted(bi_privs)} on shop.customers, not all")
    return _ok("analyst: ALL by direct grant; bi_user: ALL inherited via analyst")


# --- P3: shop.events bloated above the table_stats threshold, autovacuum off -----------------

P3_SQL = """
SELECT s.n_live_tup, s.n_dead_tup, coalesce(c.reloptions, '{}')
FROM pg_stat_user_tables s
JOIN pg_class c ON c.oid = s.relid
WHERE s.schemaname = 'shop' AND s.relname = 'events'
"""


def eval_p3(
    rows: Rows,
    dead_tuples_flag: int = mcp_config.DEAD_TUPLES_FLAG,
    dead_ratio_flag: float = mcp_config.DEAD_RATIO_FLAG,
) -> tuple[Outcome, str]:
    if not rows:
        return _absent("shop.events not found in pg_stat_user_tables")
    ((live, dead, reloptions),) = rows
    if "autovacuum_enabled=false" not in reloptions:
        return _absent(f"autovacuum is not disabled on shop.events (reloptions {reloptions})")
    ratio = dead / (live + dead) if live + dead else 0.0
    if dead < dead_tuples_flag or ratio < dead_ratio_flag:
        return _absent(
            f"dead tuples {dead} (ratio {ratio:.2f}) below the table_stats threshold "
            f"(>= {dead_tuples_flag} and >= {dead_ratio_flag:.2f})"
        )
    return _ok(f"events: {dead} dead tuples, ratio {ratio:.2f}, autovacuum off")


# --- P4: duplicate indexes on shop.products --------------------------------------------------

P4_SQL = """
SELECT array_agg(indexrelid::regclass::text ORDER BY indexrelid::regclass::text)
FROM pg_index
WHERE indrelid = 'shop.products'::regclass
GROUP BY indkey::text, indclass::text,
         coalesce(pg_get_expr(indexprs, indrelid), ''),
         coalesce(pg_get_expr(indpred, indrelid), '')
HAVING count(*) > 1
"""

P4_PAIR = ["shop.products_sku_idx", "shop.products_sku_lookup_idx"]


def eval_p4(rows: Rows) -> tuple[Outcome, str]:
    groups = [list(group) for (group,) in rows]
    if P4_PAIR not in groups:
        return _absent(f"duplicate pair {P4_PAIR} not found (duplicates: {groups})")
    return _ok("products_sku_idx and products_sku_lookup_idx are duplicates")


# --- P5: chaos-blocked waits on chaos-blocker, idle in transaction ---------------------------

P5_SQL = """
SELECT pid, application_name, state, wait_event_type, query, pg_blocking_pids(pid)
FROM pg_stat_activity
WHERE usename = 'app_user' AND pid <> pg_backend_pid()
"""


def eval_p5(rows: Rows) -> tuple[Outcome, str]:
    if any(query == INSUFFICIENT for *_, query, _blocked_by in rows):
        return _hidden("pg_stat_activity hides app_user sessions from agent_ro (pg_monitor?)")
    blockers = {
        pid
        for pid, app, state, *_ in rows
        if app == "chaos-blocker" and state == "idle in transaction"
    }
    if not blockers:
        return _absent("no chaos-blocker session idle in transaction")
    for pid, _app, _state, wait_type, query, blocked_by in rows:
        if (
            wait_type == "Lock"
            and blockers & set(blocked_by or [])
            and "shop.orders" in (query or "").lower()
        ):
            return _ok(f"pid {pid} on shop.orders is blocked by chaos-blocker")
    return _absent("chaos-blocker is idle in transaction but no session waits on it")


# --- P6: the chaos query tops app_user's statements, >= 3 calls ------------------------------

P6_SQL = """
SELECT s.query, s.calls
FROM pg_stat_statements s
JOIN pg_roles r ON r.oid = s.userid
WHERE r.rolname = 'app_user'
ORDER BY s.total_exec_time DESC
LIMIT 1
"""


def eval_p6(rows: Rows) -> tuple[Outcome, str]:
    if not rows:
        return _absent("no app_user statements in pg_stat_statements")
    ((query, calls),) = rows
    if query == INSUFFICIENT:
        return _hidden("pg_stat_statements hides query text from agent_ro (pg_read_all_stats?)")
    if "customer_id = $1" not in query:
        return _absent(f"top app_user statement is not the chaos query: {query[:80]!r}")
    if calls < 3:
        return _absent(f"chaos query has only {calls} calls (need >= 3)")
    return _ok(f"chaos query is app_user's top statement ({calls} calls)")


@dataclass(frozen=True)
class Check:
    name: str
    sql: str
    evaluate: Callable[[Rows], tuple[Outcome, str]]
    live: bool = False  # produced by the running chaos service: poll for it
    params: dict[str, Any] | None = None


CHECKS = [
    Check("P1 missing index on orders.customer_id", P1_SQL, eval_p1),
    Check("P2 analyst ALL on customers, bi_user inherits", P2_SQL, eval_p2,
          params={"privs": PRIVILEGES}),
    Check("P3 events bloated, autovacuum off", P3_SQL, eval_p3),
    Check("P4 duplicate products indexes", P4_SQL, eval_p4),
    Check("P5 blocker and blocked sessions", P5_SQL, eval_p5, live=True),
    Check("P6 chaos query tops app_user in pg_stat_statements", P6_SQL, eval_p6, live=True),
]  # fmt: skip


def run_check(conn: psycopg.Connection, check: Check) -> CheckResult:
    try:
        rows = conn.execute(check.sql, check.params).fetchall()
    except errors.InsufficientPrivilege as exc:
        return CheckResult(check.name, "not visible", first_line(exc))
    except (
        errors.UndefinedTable,
        errors.UndefinedObject,
        errors.ObjectNotInPrerequisiteState,
    ) as exc:
        return CheckResult(check.name, "not present", first_line(exc))
    except psycopg.Error as exc:
        return CheckResult(check.name, "error", first_line(exc))
    outcome, detail = check.evaluate(rows)
    return CheckResult(check.name, outcome, detail)


def scrub(text: str, url: str) -> str:
    """Remove the password of `url` from `text` (it should never be there; be sure)."""
    password = urlsplit(url).password
    return text.replace(password, "***") if password else text


def run_preflight(
    url: str,
    checks: Sequence[Check] = CHECKS,
    *,
    live_timeout_s: float = 30,
    interval_s: float = 1,
) -> list[CheckResult]:
    """Run every check as the role in `url`. Live checks are polled until `live_timeout_s`
    (chaos needs a moment after a restart). A connection failure is one "error" result."""
    try:
        conn = psycopg.connect(url, autocommit=True, connect_timeout=5)
    except psycopg.Error as exc:
        detail = scrub(first_line(exc), url)
        return [CheckResult("connect as agent_ro (AGENT_RO_DATABASE_URL)", "error", detail)]
    with conn:
        results = [run_check(conn, check) for check in checks]
        deadline = time.monotonic() + live_timeout_s
        while time.monotonic() < deadline and any(
            not r.ok and c.live and r.outcome == "not present"
            for c, r in zip(checks, results, strict=True)
        ):
            time.sleep(interval_s)
            results = [
                run_check(conn, c) if (c.live and not r.ok) else r
                for c, r in zip(checks, results, strict=True)
            ]
    return [CheckResult(r.name, r.outcome, scrub(r.detail, url)) for r in results]
