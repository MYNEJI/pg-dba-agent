# Autovacuum tuning

## Symptoms

- Large, frequently updated tables accumulate dead tuples between autovacuum runs.
- `last_autovacuum` is hours or days old on busy tables, or autovacuum runs constantly
  and never catches up.
- Warnings about transaction ID wraparound, `age(relfrozenxid)` growing.
- Autovacuum is disabled on a table (`autovacuum_enabled = false`).

## How to confirm (SQL)

Global settings:

```sql
SELECT name, setting, unit, source
FROM pg_settings
WHERE name LIKE 'autovacuum%' OR name IN ('vacuum_cost_limit', 'vacuum_cost_delay')
ORDER BY name;
```

Per-table overrides (reloptions):

```sql
SELECT c.oid::regclass AS table_name, c.reloptions
FROM pg_class c
WHERE c.relkind = 'r' AND c.reloptions IS NOT NULL;
```

When will autovacuum next trigger? Threshold = `autovacuum_vacuum_threshold +
autovacuum_vacuum_scale_factor * reltuples` (global values; per-table options override):

```sql
SELECT s.relname, s.n_dead_tup,
       round(current_setting('autovacuum_vacuum_threshold')::numeric
             + current_setting('autovacuum_vacuum_scale_factor')::numeric
               * greatest(c.reltuples, 0)::numeric) AS vacuum_threshold,
       s.last_autovacuum, s.autovacuum_count
FROM pg_stat_user_tables s
JOIN pg_class c ON c.oid = s.relid
ORDER BY s.n_dead_tup DESC
LIMIT 10;
```

Workers busy right now, and wraparound risk:

```sql
SELECT pid, relid::regclass AS table_name, phase, heap_blks_total, heap_blks_scanned
FROM pg_stat_progress_vacuum;

SELECT c.oid::regclass AS table_name, age(c.relfrozenxid) AS xid_age
FROM pg_class c
WHERE c.relkind = 'r'
ORDER BY age(c.relfrozenxid) DESC
LIMIT 5;
```

## Fix

Run manually after review. Re-enable autovacuum where it was switched off:

```sql
ALTER TABLE shop.events RESET (autovacuum_enabled);
```

For a large, busy table, trigger earlier with a smaller scale factor (default 0.2 means
"after 20% of the rows are dead"):

```sql
ALTER TABLE shop.orders SET (autovacuum_vacuum_scale_factor = 0.02,
                             autovacuum_analyze_scale_factor = 0.02);
```

If workers cannot keep up instance-wide, raise their I/O budget (takes effect on reload):

```sql
ALTER SYSTEM SET autovacuum_vacuum_cost_limit = 1000;
SELECT pg_reload_conf();
```

`autovacuum_max_workers` needs a restart and shares the same cost budget; raising it
alone does not make vacuum faster.

## Risks / what NOT to do

- Never disable autovacuum globally or on a busy table to "save I/O": bloat and
  wraparound risk follow.
- A very high cost limit lets vacuum compete with production I/O; raise it step by step
  and watch latency.
- A long-open transaction or an abandoned replication slot defeats any tuning: vacuum
  cannot remove tuples newer than the oldest snapshot. Check those first.
- `ALTER SYSTEM` changes the whole instance and survives restarts; record what you changed.
