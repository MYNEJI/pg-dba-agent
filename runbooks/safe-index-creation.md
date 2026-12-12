# Safe index creation with CREATE INDEX CONCURRENTLY

## Symptoms

- You need a new index on a table that the application writes to all day.
- A previous plain `CREATE INDEX` froze writes for minutes.
- A `CREATE INDEX CONCURRENTLY` "hangs" and never finishes.

## How to confirm (SQL)

Before you start: `CREATE INDEX CONCURRENTLY` waits for every transaction that is older
than its own phases to finish, including sessions that are idle in transaction. Check
for blocking and long-open sessions first:

```sql
SELECT pid, application_name, state,
       now() - xact_start AS xact_age,
       left(query, 120) AS query
FROM pg_stat_activity
WHERE xact_start IS NOT NULL
  AND now() - xact_start > interval '1 minute'
ORDER BY xact_start;
```

```sql
SELECT waiter.pid AS blocked_pid, blocker.pid AS blocking_pid, blocker.state
FROM pg_stat_activity waiter
JOIN pg_stat_activity blocker ON blocker.pid = ANY (pg_blocking_pids(waiter.pid));
```

During the build, watch progress (the phase names say what it waits for):

```sql
SELECT pid, relid::regclass AS table_name, phase,
       lockers_total, lockers_done, blocks_total, blocks_done
FROM pg_stat_progress_create_index;
```

After a failed or cancelled build, look for INVALID indexes:

```sql
SELECT indexrelid::regclass AS index_name, indrelid::regclass AS table_name
FROM pg_index
WHERE NOT indisvalid;
```

## Fix

Run manually after review, outside a transaction block, in a session with no
`statement_timeout` (or a large one):

```sql
SET statement_timeout = 0;
SET lock_timeout = '10s';
CREATE INDEX CONCURRENTLY orders_customer_id_idx ON shop.orders (customer_id);
```

If it fails, it leaves an INVALID index that still costs on every write. Drop it and retry:

```sql
DROP INDEX CONCURRENTLY shop.orders_customer_id_idx;
```

To rebuild an existing bloated or invalid index without blocking writes:

```sql
REINDEX INDEX CONCURRENTLY shop.orders_customer_id_idx;
```

## Risks / what NOT to do

- `CREATE INDEX CONCURRENTLY` cannot run inside `BEGIN ... COMMIT`; many migration tools
  wrap every migration in a transaction. Disable that for this migration.
- It takes about twice as long as a plain build and scans the table twice.
- If an idle-in-transaction session is open, the build waits for it indefinitely. End or
  resolve that session first (see "Idle in transaction").
- A lock_timeout failure leaves an INVALID index: check `pg_index.indisvalid` afterwards.
- Do not use plain `CREATE INDEX` on a busy table: it holds a `SHARE` lock that blocks all
  writes for the whole build.
- Only one concurrent build per table at a time; do not start them in parallel.
