# Connection saturation

## Symptoms

- Clients get `FATAL: sorry, too many clients already` or
  `FATAL: too many connections for role "..."`.
- Many sessions are `idle`; the application opened a pool per process or leaks connections.
- Memory pressure: every backend is a process with its own memory.

## How to confirm (SQL)

Current connections against the limit:

```sql
SELECT count(*) AS connections,
       current_setting('max_connections')::int AS max_connections,
       current_setting('superuser_reserved_connections')::int AS reserved_for_superuser
FROM pg_stat_activity
WHERE backend_type = 'client backend';
```

Who holds them, and in which state:

```sql
SELECT usename, application_name, client_addr, state, count(*) AS sessions
FROM pg_stat_activity
WHERE backend_type = 'client backend'
GROUP BY usename, application_name, client_addr, state
ORDER BY sessions DESC;
```

Per-role and per-database limits (`-1` means no limit):

```sql
SELECT rolname, rolconnlimit FROM pg_roles WHERE rolcanlogin ORDER BY rolname;
SELECT datname, datconnlimit FROM pg_database WHERE datallowconn;
```

Long idle sessions (leaked or oversized pools):

```sql
SELECT pid, usename, application_name, now() - state_change AS idle_for
FROM pg_stat_activity
WHERE state = 'idle' AND backend_type = 'client backend'
ORDER BY state_change
LIMIT 20;
```

## Fix

Use a connection pooler (PgBouncer in transaction mode) and size application pools so
that the sum of all pools stays below `max_connections`. Cap individual roles, run
manually after review:

```sql
ALTER ROLE analyst CONNECTION LIMIT 10;
```

Close idle sessions that are known leaks (replace 12345):

```sql
SELECT pg_terminate_backend(12345);
```

PostgreSQL 14+ can also end idle sessions automatically with `idle_session_timeout`
(set per role, not globally, if the application uses a pool).

## Risks / what NOT to do

- Do not just raise `max_connections` to thousands: each backend costs memory, and
  more active backends than CPU cores make everything slower. It also needs a restart.
- Do not terminate sessions in bulk without knowing which application owns them; the
  application may retry and make the storm worse.
- Keep `superuser_reserved_connections` so an administrator can still connect.
- A pooler in transaction mode breaks session state (session-level `SET`, advisory
  locks, `LISTEN`, held cursors); check the application first.
