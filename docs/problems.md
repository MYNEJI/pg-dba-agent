# Seeded problems: answer key

Every problem the demo database contains on purpose, how to detect it, and the expected fix.
P1–P4 are created once by `db/init/02_problems.sql`; P5–P6 are kept alive by `chaos/run.py`.
`tests/test_seed.py` checks that each one is observable as `agent_ro`.

All fix SQL is a recommendation: **run manually after review**. The agent never executes it.

| ID | Problem | Where | Created by |
|---|---|---|---|
| P1 | No index on `shop.orders.customer_id` | `shop.orders` | `01_schema.sql` (index deliberately absent) |
| P2 | `analyst` has ALL privileges on PII table; `bi_user` inherits them via membership | `shop.customers` | `02_problems.sql` |
| P3 | Table bloat, autovacuum disabled | `shop.events` | `02_problems.sql` |
| P4 | Two identical indexes | `shop.products` | `02_problems.sql` |
| P5 | Session blocked by an idle-in-transaction session | `shop.orders` row `id = 1` | `chaos/run.py` |
| P6 | Frequent full-scan query on top of `pg_stat_statements` | `shop.orders` | `chaos/run.py` |

P1 and P6 are linked: P6 is slow because of P1. Creating the index fixes both, and
`make reset` brings both back.

---

## P1 — missing index on `orders.customer_id`

**Symptoms.** "The orders page is slow." Looking up one customer's orders scans all ~1M rows.
The foreign key `orders.customer_id → customers.id` exists, but Postgres does not index the
referencing column automatically.

**Detect.**
```sql
-- Indexes on orders and their leading column: customer_id is not among them.
SELECT i.indexrelid::regclass AS index, a.attname AS leading_column
FROM pg_index i
JOIN pg_attribute a ON a.attrelid = i.indrelid AND a.attnum = i.indkey[0]
WHERE i.indrelid = 'shop.orders'::regclass;

-- The plan is a (Parallel) Seq Scan on orders with Filter: (customer_id = ...).
EXPLAIN SELECT * FROM shop.orders WHERE customer_id = 42 ORDER BY created_at DESC;
```

**Fix.**
```sql
CREATE INDEX CONCURRENTLY orders_customer_id_idx ON shop.orders (customer_id);
```
`CONCURRENTLY` avoids blocking writes during the build; it cannot run inside a transaction,
and a failed build leaves an `INVALID` index that must be dropped. While P5 is active, the
concurrent build waits for the idle transaction to finish, so deal with P5 first.

## P2 — `analyst` has ALL on `shop.customers` (PII)

**Symptoms.** "Who can read customers?" A reporting role can read, change and delete
customer emails and phone numbers, and truncate the table.

**Detect.** Read the ACL directly. `information_schema.role_table_grants` only shows grants
the *current* role is involved in, so it hides this grant from `agent_ro`.
```sql
SELECT acl.grantee::regrole AS grantee, acl.privilege_type, acl.grantor::regrole AS grantor
FROM pg_class c, aclexplode(c.relacl) acl
WHERE c.oid = 'shop.customers'::regclass
ORDER BY 1, 2;

-- Effective privileges, including those inherited through role membership:
SELECT p, has_table_privilege('analyst', 'shop.customers', p)
FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) p;
```

**Fix.** Least privilege: revoke everything, then grant read access to non-PII columns only.
```sql
REVOKE ALL ON shop.customers FROM analyst;
GRANT SELECT (id, country, created_at) ON shop.customers TO analyst;
```
Check first which reports use `analyst`; a column grant breaks `SELECT *`.

### P2, part 2 — `bi_user` inherits that access

**Symptoms.** `bi_user` is not in the ACL of `shop.customers` at all, yet it has every
privilege on it: it is a member of `analyst` (with `INHERIT`, the default), so it
inherits analyst's ALL. Reviewing only the table's direct grants misses it.

**Detect.** Effective privileges plus membership; `object_privileges` reports each of
bi_user's privileges with source `inherited via analyst`.
```sql
-- bi_user has no direct grant...
SELECT count(*) FROM pg_class c, aclexplode(c.relacl) acl
WHERE c.oid = 'shop.customers'::regclass AND acl.grantee = 'bi_user'::regrole;  -- 0

-- ...but has every privilege, through membership in analyst:
SELECT p, has_table_privilege('bi_user', 'shop.customers', p)
FROM unnest(ARRAY['SELECT','INSERT','UPDATE','DELETE','TRUNCATE','REFERENCES','TRIGGER']) p;

SELECT m.member::regrole, m.roleid::regrole, m.inherit_option
FROM pg_auth_members m WHERE m.member = 'bi_user'::regrole;
```

**Fix.** Fixing part 1 (`REVOKE ALL ... FROM analyst`) also removes bi_user's access to
PII. Then decide whether bi_user should be in `analyst` at all; if not:
```sql
REVOKE analyst FROM bi_user;
```
`bi_user` is `NOLOGIN` in the demo, so the risk here is structural (anyone later given
`bi_user`, or LOGIN on it, gets ALL on customers), not an open login.

## P3 — `shop.events` is bloated, autovacuum disabled

**Symptoms.** There is one dead tuple for every live one; scans read both.
A batch job updated every row (`processed = true`), and with `autovacuum_enabled = false`
nothing reclaims the old row versions.

**Detect.**
```sql
SELECT s.relname, s.n_live_tup, s.n_dead_tup,
       round(s.n_dead_tup::numeric / nullif(s.n_live_tup + s.n_dead_tup, 0), 2) AS dead_ratio,
       s.last_vacuum, s.last_autovacuum, c.reloptions,
       pg_size_pretty(pg_total_relation_size(s.relid)) AS total_size
FROM pg_stat_user_tables s
JOIN pg_class c ON c.oid = s.relid
WHERE s.schemaname = 'shop'
ORDER BY dead_ratio DESC NULLS LAST;
```
Expected right after `make reset`: `events` with `n_live_tup` 200000, `n_dead_tup` 200000,
dead ratio 0.50, never vacuumed, `reloptions = {autovacuum_enabled=false}`.

**Fix.**
```sql
ALTER TABLE shop.events RESET (autovacuum_enabled);
VACUUM (VERBOSE, ANALYZE) shop.events;
```
Plain `VACUUM` makes the space reusable but does not shrink the file. `VACUUM FULL` does,
but takes an `ACCESS EXCLUSIVE` lock for the whole rewrite; prefer `pg_repack` on a busy
table. While P5's idle transaction is open, VACUUM cannot remove tuples that are newer than
that transaction.

## P4 — duplicate indexes on `shop.products(sku)`

**Symptoms.** Two indexes with the same definition: `products_sku_idx` and
`products_sku_lookup_idx`. One is redundant: extra disk, extra write cost, no benefit.

**Detect.** Compare structure, not usage: `idx_scan` counters reset with the statistics, and
the planner picks one of two identical indexes arbitrarily.
```sql
SELECT indrelid::regclass AS table_name,
       array_agg(indexrelid::regclass ORDER BY indexrelid::regclass::text) AS duplicates
FROM pg_index
GROUP BY indrelid, indkey::text, indclass::text,
         coalesce(pg_get_expr(indexprs, indrelid), ''),
         coalesce(pg_get_expr(indpred, indrelid), '')
HAVING count(*) > 1;

SELECT indexrelname, idx_scan FROM pg_stat_user_indexes WHERE relname = 'products';
```

**Fix.**
```sql
DROP INDEX CONCURRENTLY shop.products_sku_lookup_idx;
```
Keep the one that backs a constraint, if any (neither does here). Check replicas too:
`idx_scan` on the primary says nothing about queries that run on a standby.

## P5 — session blocked by an idle-in-transaction session

**Symptoms.** "My update is hanging." Session `chaos-blocked` waits on a row lock for
`shop.orders` `id = 1`. The holder, `chaos-blocker`, ran an `UPDATE` in a transaction and
never committed: `state = 'idle in transaction'`.

**Detect.**
```sql
SELECT waiter.pid AS blocked_pid, waiter.application_name AS blocked_app,
       waiter.query AS blocked_query, now() - waiter.query_start AS waiting_for,
       blocker.pid AS blocking_pid, blocker.application_name AS blocking_app,
       blocker.state AS blocking_state, blocker.query AS blocking_last_query,
       now() - blocker.xact_start AS blocking_xact_age
FROM pg_stat_activity waiter
JOIN pg_stat_activity blocker ON blocker.pid = ANY (pg_blocking_pids(waiter.pid))
WHERE waiter.wait_event_type = 'Lock';
```

**Fix.** End the blocking transaction. Prefer asking the owning application to commit or
roll back; otherwise:
```sql
SELECT pg_terminate_backend(<blocking_pid>);  -- its open transaction is rolled back
```
`pg_cancel_backend` does not help: an idle session has no running query to cancel.
Prevent recurrence with `idle_in_transaction_session_timeout` (per role or database).
In this demo, chaos recreates the pair a second later.

## P6 — frequent full-scan query on top of `pg_stat_statements`

**Symptoms.** One statement dominates total execution time:
`SELECT ... FROM shop.orders WHERE customer_id = $1 ORDER BY created_at DESC`, run by
`app_user` every 2 seconds. Each call is a parallel seq scan of ~1M rows (about 30–40 ms
on the development machine), where an index lookup would take well under a millisecond.

**Detect.**
```sql
SELECT r.rolname, s.calls, round(s.mean_exec_time::numeric, 1) AS mean_ms,
       round(s.total_exec_time::numeric) AS total_ms, s.rows, s.query
FROM pg_stat_statements s
JOIN pg_roles r ON r.oid = s.userid
ORDER BY s.total_exec_time DESC
LIMIT 10;
```
Then `EXPLAIN` the statement with a sample value to see the seq scan (P1).

**Fix.** Same as P1: `CREATE INDEX CONCURRENTLY orders_customer_id_idx ON shop.orders
(customer_id);`. An index on `(customer_id, created_at DESC)` would also remove the sort.
Then check the result with `pg_stat_statements_reset()` and the new `mean_exec_time`.
