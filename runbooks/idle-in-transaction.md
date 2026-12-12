# Idle in transaction: sessions that hold locks and do nothing

## Symptoms

- A session in `pg_stat_activity` with `state = 'idle in transaction'` for minutes or hours.
- Other sessions wait on it (row updates hang, DDL queues up).
- VACUUM cannot remove dead tuples newer than its snapshot, so bloat grows everywhere.
- `CREATE INDEX CONCURRENTLY` waits for it to finish.
- Typical causes: an application that opens a transaction and forgets to commit on an
  error path, a debugger stopped mid-request, an interactive `psql` session with `BEGIN`.

## How to confirm (SQL)

Idle-in-transaction sessions, oldest first:

```sql
SELECT pid, usename, application_name, client_addr,
       now() - xact_start AS xact_age,
       now() - state_change AS idle_for,
       backend_xmin,
       left(query, 200) AS last_query
FROM pg_stat_activity
WHERE state IN ('idle in transaction', 'idle in transaction (aborted)')
ORDER BY xact_start;
```

Does it block anyone? A blocker that is idle in transaction appears here:

```sql
SELECT blocker.pid AS blocking_pid, blocker.state,
       count(*) AS sessions_blocked
FROM pg_stat_activity waiter
JOIN pg_stat_activity blocker ON blocker.pid = ANY (pg_blocking_pids(waiter.pid))
WHERE blocker.state LIKE 'idle in transaction%'
GROUP BY blocker.pid, blocker.state;
```

Is a timeout configured?

```sql
SELECT name, setting, unit, source
FROM pg_settings
WHERE name = 'idle_in_transaction_session_timeout';
```

## Fix

Run manually after review. Ask the application owner to commit or roll back; otherwise
end the session (its transaction is rolled back):

```sql
SELECT pg_terminate_backend(12345);  -- replace 12345 with the idle session's pid
```

Prevent recurrence with a timeout, per role or per database rather than globally:

```sql
ALTER ROLE app_user SET idle_in_transaction_session_timeout = '60s';
```

It applies to new sessions of that role. Then fix the application: always commit or roll
back, including on exceptions, and do not keep a transaction open while waiting for
user input or a remote call.

## Risks / what NOT to do

- `pg_cancel_backend` does not help: an idle session runs no statement.
- Terminating rolls back the session's work; the application must handle the
  dropped connection (the pool usually reconnects).
- Do not set a very short global timeout: legitimate batch jobs and admin sessions may
  pause between statements. Start with the application role.
- Do not confuse `idle` (no transaction, harmless) with `idle in transaction`.
