# Long-running queries

## Symptoms

- A report or ad-hoc query has been running for many minutes.
- CPU or I/O stays high; other queries slow down.
- VACUUM falls behind (the query's snapshot holds back cleanup), replication lag on a
  standby with `hot_standby_feedback`.

## How to confirm (SQL)

Statements running longer than five minutes:

```sql
SELECT pid, usename, application_name, client_addr,
       now() - query_start AS running_for,
       wait_event_type, wait_event,
       left(query, 200) AS query
FROM pg_stat_activity
WHERE state = 'active'
  AND backend_type = 'client backend'
  AND pid <> pg_backend_pid()
  AND now() - query_start > interval '5 minutes'
ORDER BY query_start;
```

A non-NULL `wait_event_type = 'Lock'` means it is blocked, not slow: see "Lock
contention". `IO` waits mean it is reading a lot from disk.

Timeouts in force:

```sql
SELECT name, setting, unit, source
FROM pg_settings
WHERE name IN ('statement_timeout', 'idle_in_transaction_session_timeout', 'lock_timeout');
```

## Fix

Run manually after review. Cancel the statement first; terminate only if cancel does not
work:

```sql
SELECT pg_cancel_backend(12345);     -- replace 12345: cancels the running statement
SELECT pg_terminate_backend(12345);  -- replace 12345: ends the session, rolls back
```

Set a timeout for the roles that run ad-hoc or reporting queries:

```sql
ALTER ROLE analyst SET statement_timeout = '5min';
```

Then look at the plan of the statement (see "Reading EXPLAIN plans") and move heavy
reporting to a replica.

## Risks / what NOT to do

- Cancelling a long UPDATE or DELETE rolls back everything it did; the rollback itself
  takes time.
- Do not set a low global `statement_timeout`: migrations, VACUUM-heavy jobs and
  backups may legitimately run long. Set it per role.
- Do not kill autovacuum workers to make a query faster; anti-wraparound vacuum will
  start again and the problem returns.
- Check with the query's owner first when it is a business report or a migration.
