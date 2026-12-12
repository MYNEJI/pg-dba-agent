# Table bloat and VACUUM

## Symptoms

- A table is much larger on disk than its row count justifies; scans of it got slower.
- `n_dead_tup` is a large share of `n_live_tup + n_dead_tup` (say 20% or more).
- `last_autovacuum` is NULL or very old for a table that is updated or deleted from.
- Causes: autovacuum disabled on the table (`autovacuum_enabled = false`), a mass
  UPDATE/DELETE, autovacuum too slow for the write rate, or a long-open transaction that
  holds back the cleanup horizon.

## How to confirm (SQL)

Dead tuple ratio, last vacuum and table options:

```sql
SELECT s.schemaname, s.relname, s.n_live_tup, s.n_dead_tup,
       round(s.n_dead_tup::numeric / nullif(s.n_live_tup + s.n_dead_tup, 0), 2) AS dead_ratio,
       s.last_vacuum, s.last_autovacuum, s.autovacuum_count,
       c.reloptions,
       pg_size_pretty(pg_total_relation_size(s.relid)) AS total_size
FROM pg_stat_user_tables s
JOIN pg_class c ON c.oid = s.relid
ORDER BY s.n_dead_tup DESC
LIMIT 10;
```

Tables with autovacuum switched off:

```sql
SELECT c.oid::regclass AS table_name, c.reloptions
FROM pg_class c
WHERE c.relkind = 'r'
  AND c.reloptions::text[] && ARRAY['autovacuum_enabled=false', 'autovacuum_enabled=off'];
```

Anything holding back cleanup (old transactions, replication slots):

```sql
SELECT pid, state, now() - xact_start AS xact_age, backend_xmin
FROM pg_stat_activity
WHERE backend_xmin IS NOT NULL
ORDER BY age(backend_xmin) DESC
LIMIT 5;

SELECT slot_name, active, xmin, catalog_xmin FROM pg_replication_slots;
```

`n_dead_tup` is an estimate; `pgstattuple` gives exact numbers but reads the whole table.

## Fix

Run manually after review:

```sql
-- Re-enable autovacuum if it was switched off for the table.
ALTER TABLE shop.events RESET (autovacuum_enabled);

-- Reclaim dead tuples for reuse and refresh planner statistics. Does not block reads or writes.
VACUUM (VERBOSE, ANALYZE) shop.events;
```

Plain `VACUUM` makes space reusable inside the file; it does not shrink the file (except
empty pages at the end). To give space back to the OS, rewrite the table, preferably with
`pg_repack` (online). If a long transaction holds back the horizon, end it first, or
VACUUM removes nothing.

## Risks / what NOT to do

- `VACUUM FULL` takes an `ACCESS EXCLUSIVE` lock for the whole rewrite: no reads, no
  writes. Do not run it on a busy table in business hours. It also needs free disk for a
  full copy.
- Do not leave `autovacuum_enabled = false` on a table that is written to; besides
  bloat, it risks transaction ID wraparound (the anti-wraparound vacuum still runs, but
  late and expensive).
- Do not schedule a manual `VACUUM` as a substitute for tuning autovacuum
  (see "Autovacuum tuning").
- `VACUUM` cannot run inside a transaction block.
