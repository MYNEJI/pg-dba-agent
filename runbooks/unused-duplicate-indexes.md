# Unused and duplicate indexes

## Symptoms

- Writes (INSERT/UPDATE) got slower; the table's indexes are larger than the table.
- Two indexes with the same definition under different names (often one created by a
  migration, one by hand "for a lookup").
- Indexes with `idx_scan = 0` since the statistics were last reset.

## How to confirm (SQL)

Duplicate indexes: same table, same columns, operator classes, expressions and predicate.
Compare structure, not usage:

```sql
SELECT indrelid::regclass AS table_name,
       array_agg(indexrelid::regclass ORDER BY indexrelid::regclass::text) AS duplicates,
       pg_size_pretty(sum(pg_relation_size(indexrelid))) AS total_size
FROM pg_index
GROUP BY indrelid, indkey::text, indclass::text, indcollation::text,
         coalesce(pg_get_expr(indexprs, indrelid), ''),
         coalesce(pg_get_expr(indpred, indrelid), '')
HAVING count(*) > 1;
```

Unused indexes (excluding unique and primary key indexes, which enforce constraints):

```sql
SELECT s.schemaname, s.relname AS table_name, s.indexrelname AS index_name,
       s.idx_scan, s.last_idx_scan,
       pg_size_pretty(pg_relation_size(s.indexrelid)) AS size
FROM pg_stat_user_indexes s
JOIN pg_index i ON i.indexrelid = s.indexrelid
WHERE s.idx_scan = 0
  AND NOT i.indisunique
  AND NOT i.indisprimary
ORDER BY pg_relation_size(s.indexrelid) DESC;
```

Since when have the counters been collecting?

```sql
SELECT datname, stats_reset FROM pg_stat_database WHERE datname = current_database();
```

## Fix

Run manually after review. Drop the redundant copy without blocking writes:

```sql
DROP INDEX CONCURRENTLY shop.products_sku_lookup_idx;
```

- Of two duplicates, keep the one that backs a constraint (`pg_constraint.conindid`),
  if any.
- For an unused index, save its definition first so it can be recreated:
  `SELECT pg_get_indexdef('shop.products_sku_lookup_idx'::regclass);`

## Risks / what NOT to do

- `idx_scan = 0` is weak evidence on its own: counters reset with `pg_stat_reset()` and
  after a crash, and a monthly report may not have run since. Check `stats_reset`.
- Scans on a standby are not counted on the primary. Check every replica before
  dropping an "unused" index.
- Never drop an index that backs a PRIMARY KEY, UNIQUE or exclusion constraint.
- Plain `DROP INDEX` takes an `ACCESS EXCLUSIVE` lock on the table; use `CONCURRENTLY`,
  which cannot run inside a transaction block.
- Do not drop an index because a *different* index covers it partly without checking the
  queries: `(a)` and `(a, b)` overlap, but `(a)` is smaller and may be the one in use.
