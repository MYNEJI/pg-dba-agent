# Slow query triage with pg_stat_statements

## Symptoms

- "The database is slow" with no single obvious query.
- Higher CPU or I/O than usual; application latency up across many endpoints.
- You need to know which statements to look at first.

## How to confirm (SQL)

Requires the `pg_stat_statements` extension (`shared_preload_libraries` plus
`CREATE EXTENSION pg_stat_statements` in the database).

Top statements by total execution time (the best first cut: frequency times cost):

```sql
SELECT r.rolname, s.calls,
       round(s.mean_exec_time::numeric, 2) AS mean_ms,
       round(s.total_exec_time::numeric) AS total_ms,
       round((100 * s.total_exec_time / sum(s.total_exec_time) OVER ())::numeric, 1) AS pct,
       s.rows,
       left(s.query, 200) AS query
FROM pg_stat_statements s
JOIN pg_roles r ON r.oid = s.userid
ORDER BY s.total_exec_time DESC
LIMIT 10;
```

Statements that read the most from disk (cache misses) or spill to temp files:

```sql
SELECT left(query, 120) AS query, calls, shared_blks_read, shared_blks_hit,
       temp_blks_written
FROM pg_stat_statements
ORDER BY shared_blks_read + temp_blks_written DESC
LIMIT 10;
```

Since when the counters are collecting:

```sql
SELECT stats_reset, dealloc FROM pg_stat_statements_info;
```

Read the result:

- High `total` with low `mean` and huge `calls`: an N+1 pattern or a missing cache.
- High `mean` with few `rows` per call: usually a missing index (see "Missing index").
- Then take the statement text and look at its plan (see "Reading EXPLAIN plans").
  Replace `$1` with a realistic value to get a specific plan.

## Fix

The fix depends on the statement: an index, a rewritten query, fewer calls from the
application. After a change, measure again from a clean baseline (run manually after
review):

```sql
SELECT pg_stat_statements_reset();
```

## Risks / what NOT to do

- `pg_stat_statements_reset()` erases history for everyone; note the current top list first.
- Query text is normalized (`$1`): you do not see which values were slow. Plan with a
  realistic value, not with an empty or atypical one.
- Do not tune the statement with the highest mean if it runs twice a day; total time is
  what users feel.
- Do not run `EXPLAIN ANALYZE` on a data-modifying statement in production: it executes it.
- `pg_stat_statements` shows the text of other users' statements only to superusers and
  members of `pg_read_all_stats`.
