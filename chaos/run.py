"""Chaos service: keeps two live problems running against the shop database.

P5  A blocker session updates one row of shop.orders and stays idle in transaction.
    A second session updates the same row and waits on the row lock.
P6  The "orders of one customer" query runs every few seconds. With no index on
    orders.customer_id (P1) it is a full scan and rises to the top of pg_stat_statements.

Runs as app_user. Answer key: docs/problems.md.
"""

from __future__ import annotations

import contextlib
import logging
import os
import random
import signal
import threading
import time

import psycopg
from psycopg.types.numeric import Int4

LOCKED_ORDER_ID = 1
SLOW_QUERY = """
    SELECT id, product_id, quantity, amount, status, created_at
    FROM shop.orders
    WHERE customer_id = %s
    ORDER BY created_at DESC
"""

log = logging.getLogger("chaos")
stop = threading.Event()


def connect(url: str, app_name: str, autocommit: bool) -> psycopg.Connection:
    """Connect, retrying until the database accepts connections or we are stopped."""
    while not stop.is_set():
        try:
            return psycopg.connect(url, application_name=app_name, autocommit=autocommit)
        except psycopg.OperationalError as exc:
            log.warning("%s: cannot connect yet (%s); retrying", app_name, exc)
            stop.wait(2)
    raise SystemExit(0)


def lock_contention(url: str) -> None:
    """P5: hold a row lock in an idle transaction and keep a second session blocked on it.

    The blocked UPDATE only returns if the blocker's transaction ends (killed by a DBA,
    or the connection dropped). Then both sessions are rebuilt so the problem comes back.
    """
    while not stop.is_set():
        blocker = connect(url, "chaos-blocker", autocommit=False)
        blocked = connect(url, "chaos-blocked", autocommit=False)
        try:
            blocker.execute(
                "UPDATE shop.orders SET status = 'paid' WHERE id = %s", (Int4(LOCKED_ORDER_ID),)
            )
            log.info("P5: blocker holds row lock on shop.orders id=%s", LOCKED_ORDER_ID)
            # Blocks until the blocker's transaction is gone.
            blocked.execute(
                "UPDATE shop.orders SET status = 'cancelled' WHERE id = %s",
                (Int4(LOCKED_ORDER_ID),),
            )
            log.warning("P5: blocked update went through; blocker is gone, recreating")
        except psycopg.Error as exc:
            log.warning("P5: session error (%s); recreating", exc)
        finally:
            for conn in (blocked, blocker):
                with contextlib.suppress(psycopg.Error):
                    conn.rollback()
                conn.close()
        stop.wait(1)


def slow_query_loop(url: str, interval_s: float) -> None:
    """P6: run the customer-orders query forever, with a reproducible customer sequence."""
    rng = random.Random(42)
    conn: psycopg.Connection | None = None
    while not stop.is_set():
        try:
            if conn is None or conn.closed:
                conn = connect(url, "chaos-slow-query", autocommit=True)
            # Int4: psycopg sends small ints as int2 and larger ones as int4, which would
            # split this query into two pg_stat_statements entries.
            customer_id = Int4(rng.randint(1, 50_000))
            started = time.monotonic()
            rows = conn.execute(SLOW_QUERY, (customer_id,)).fetchall()
            elapsed_ms = (time.monotonic() - started) * 1000
            log.info("P6: customer %s -> %s orders in %.0f ms", customer_id, len(rows), elapsed_ms)
        except psycopg.Error as exc:
            log.warning("P6: query failed (%s); reconnecting", exc)
            conn = None
        stop.wait(interval_s)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    url = os.environ["CHAOS_DATABASE_URL"]
    interval_s = float(os.environ.get("CHAOS_SLOW_QUERY_INTERVAL_S", "2"))

    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())

    # Daemon threads: the blocked UPDATE cannot be interrupted, so on shutdown we just exit.
    threading.Thread(target=lock_contention, args=(url,), daemon=True).start()
    threading.Thread(target=slow_query_loop, args=(url, interval_s), daemon=True).start()
    log.info("chaos running (P5 lock contention, P6 slow query every %.1fs)", interval_s)
    stop.wait()
    log.info("chaos stopping")


if __name__ == "__main__":
    main()
