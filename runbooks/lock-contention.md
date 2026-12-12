# Lock contention: blocked sessions

## Symptoms

- "My update is hanging", requests time out, but CPU and I/O are low.
- `pg_stat_activity` shows sessions with `wait_event_type = 'Lock'`.
- Waits pile up behind one session: a long transaction, a migration (`ALTER TABLE`), or a
  session that is idle in transaction.
- Row locks show up as waits on `transactionid` (the waiter waits for the holder's
  transaction to end), table locks as waits on `relation`.

## How to confirm (SQL)

Every blocked session paired with the session that blocks it:

```sql
SELECT waiter.pid AS blocked_pid,
       waiter.application_name AS blocked_app,
       waiter.wait_event_type || ':' || waiter.wait_event AS waiting_on,
       now() - waiter.query_start AS waiting_for,
       left(waiter.query, 200) AS blocked_query,
       blocker.pid AS blocking_pid,
       blocker.application_name AS blocking_app,
       blocker.state AS blocking_state,
       now() - blocker.xact_start AS blocking_xact_age,
       left(blocker.query, 200) AS blocking_last_query
FROM pg_stat_activity waiter
JOIN pg_stat_activity blocker ON blocker.pid = ANY (pg_blocking_pids(waiter.pid))
WHERE waiter.wait_event_type = 'Lock'
ORDER BY waiting_for DESC;
```

Locks held and requested per table (granted = false is a waiter):

```sql
SELECT l.pid, l.locktype, l.relation::regclass AS relation, l.mode, l.granted,
       a.state, a.application_name
FROM pg_locks l
JOIN pg_stat_activity a ON a.pid = l.pid
WHERE l.relation IS NOT NULL
  AND a.datname = current_database()
ORDER BY l.relation, l.granted DESC;
```

The blocker's `state` decides the fix: `active` means it is still working, `idle in
transaction` means it holds locks and does nothing (see "Idle in transaction").

## Fix

Run manually after review. First ask the owner of the blocking session to commit or roll
back. If that is not possible, end it:

```sql
-- Cancel the running statement of an ACTIVE blocker (the transaction stays open
-- if the client catches the error, so check again afterwards). Replace 12345.
SELECT pg_cancel_backend(12345);

-- End the whole session; its open transaction is rolled back. Replace 12345.
SELECT pg_terminate_backend(12345);
```

Prevent recurrence:

```sql
-- Fail fast instead of queueing forever (per role, or per migration session).
ALTER ROLE app_user SET lock_timeout = '5s';
```

Keep transactions short; take locks in a consistent order; run DDL with a low
`lock_timeout` and retry, so a migration does not queue every query behind it.

## Risks / what NOT to do

- Terminating a session rolls back all its uncommitted work. Find out what it is
  (application, user, query, transaction age) before you end it.
- `pg_cancel_backend` does nothing useful for an idle-in-transaction blocker: there is no
  running statement to cancel.
- Do not terminate the *blocked* session: it is the victim, not the cause.
- Never kill sessions of `walsender`, `autovacuum launcher` or other background
  processes to "free locks".
- Do not raise `deadlock_timeout` or remove `lock_timeout` to make errors go away.
