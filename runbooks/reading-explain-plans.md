# Reading EXPLAIN plans

## Symptoms

- You have one slow statement and need to know where its time goes.
- The plan has more nodes than you can read at a glance.

## How to confirm (SQL)

Plain `EXPLAIN` plans the statement without running it: estimated costs and rows only.

```sql
EXPLAIN SELECT id, status FROM shop.orders WHERE customer_id = 42;
```

JSON output is easier for tools to read:

```sql
EXPLAIN (FORMAT JSON) SELECT id, status FROM shop.orders WHERE customer_id = 42;
```

A statement with `$1` parameters can be planned as a generic plan (PostgreSQL 16+):

```sql
EXPLAIN (GENERIC_PLAN) SELECT id, status FROM shop.orders WHERE customer_id = $1;
```

`EXPLAIN (ANALYZE, BUFFERS)` runs the statement and adds real times, row counts and
buffer reads. Only for a SELECT, and only where running it is acceptable.

What to look for, from the most common:

- `Seq Scan` on a large table with a `Filter` that keeps few rows: missing index.
- `Rows Removed by Filter` (ANALYZE) much larger than the rows returned: same.
- Estimated `rows` far from actual rows (ANALYZE): stale or insufficient statistics;
  run `ANALYZE` on the table, or raise the column's statistics target.
- `Sort` with `Sort Method: external merge`: the sort spilled to disk; an index matching
  the `ORDER BY` or more `work_mem` for that query.
- `Nested Loop` whose outer side has many rows: each outer row repeats the inner scan.
- `Hash Join` with `Batches` > 1: the hash did not fit in `work_mem`.
- Cost is in arbitrary units; compare plans of the same query, not across queries.
- Read from the innermost node outwards; a node's time includes its children.

## Fix

The plan points to the fix: an index (see "Missing index" and "Safe index creation"),
fresh statistics, or a rewritten query. Refresh statistics, run manually after review:

```sql
ANALYZE shop.orders;
```

## Risks / what NOT to do

- `EXPLAIN ANALYZE` executes the statement. On INSERT/UPDATE/DELETE it changes data
  (unless wrapped in a transaction that is rolled back), and a slow SELECT costs as much
  as it does in production. Never run it on a write statement in production.
- Do not tune by plain EXPLAIN costs alone when estimates are wrong; confirm with real
  timings in a safe environment.
- Plans differ between environments with different data sizes and settings; reproduce
  with production-like data.
- `SELECT *` in a test query can change the plan (no index-only scan); use the columns
  the application really selects.
