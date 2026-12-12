# Missing index: sequential scans on a large table

## Symptoms

- One page or endpoint got slow as the table grew ("the orders page is slow").
- The statement is at the top of `pg_stat_statements` by total time, with a mean of
  tens of milliseconds for a query that returns a handful of rows.
- `pg_stat_user_tables`: many `seq_scan`, few or no `idx_scan`, huge `seq_tup_read`.
- The plan has a `Seq Scan` (or `Parallel Seq Scan`) with a selective `Filter`.
- Typical cause: a foreign key column. Postgres indexes the referenced primary key,
  never the referencing column.

## How to confirm (SQL)

Large tables read mostly by sequential scans:

```sql
SELECT relname, n_live_tup, seq_scan, seq_tup_read, idx_scan,
       seq_tup_read / greatest(seq_scan, 1) AS avg_rows_per_seq_scan
FROM pg_stat_user_tables
WHERE n_live_tup > 100000
ORDER BY seq_tup_read DESC
LIMIT 10;
```

Indexes that exist on the table and their columns (replace the table name):

```sql
SELECT i.indexrelid::regclass AS index_name,
       pg_get_indexdef(i.indexrelid) AS definition
FROM pg_index i
WHERE i.indrelid = 'shop.orders'::regclass;
```

Foreign key columns without an index whose leading column matches:

```sql
SELECT c.conrelid::regclass AS table_name, c.conname, a.attname AS fk_column
FROM pg_constraint c
JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
WHERE c.contype = 'f'
  AND NOT EXISTS (
      SELECT 1 FROM pg_index i
      WHERE i.indrelid = c.conrelid AND i.indkey[0] = c.conkey[1]
  );
```

The plan of the slow statement, with a real sample value (plain EXPLAIN, not executed):

```sql
EXPLAIN SELECT id, created_at FROM shop.orders WHERE customer_id = 42 ORDER BY created_at DESC;
```

Look for `Seq Scan on orders` with `Filter: (customer_id = 42)` and few estimated rows.

## Fix

Run manually after review. Build the index without blocking writes:

```sql
CREATE INDEX CONCURRENTLY orders_customer_id_created_at_idx
    ON shop.orders (customer_id, created_at DESC);
```

- Lead with the column in the `WHERE` equality; add the `ORDER BY` column second to
  remove the sort as well. An index on `(customer_id)` alone is enough if the result is small.
- Check afterwards: the plan shows `Index Scan` and `mean_exec_time` in
  `pg_stat_statements` drops (reset its counters first with `pg_stat_statements_reset()`).
- See the runbook "Safe index creation" before running it on a busy table.

## Risks / what NOT to do

- Do not use plain `CREATE INDEX` on a busy table: it blocks every INSERT, UPDATE and
  DELETE for the whole build.
- Do not run `CREATE INDEX CONCURRENTLY` inside a transaction block: it fails.
- A concurrent build waits for older open transactions, including idle-in-transaction
  sessions. Check for them first.
- Every index slows writes and takes disk. Do not index every column "just in case";
  index the predicates of the statements that actually cost time.
- Do not judge by `EXPLAIN ANALYZE` on production for a write statement: it executes it.
