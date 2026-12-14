# Agent log

Mistakes the coding agent (Claude Code) made that I caught in review, and problems it reported itself. Each entry says what happened, how it was caught, what I decided and where the evidence is. The review was done by a second Claude session with no shared context with the coding agent; I relayed it and made the decisions. The entries were drafted by the second Claude session from the session transcripts, checked against git, and written to this file by Claude Code at my request; I read and approved them.

## Mistakes I caught

### 1. Phase 2a plan: a test that passes either way
- **What the agent did:** its plan for the `explain_query` safety tests included "pid and backend_start of chaos-blocker do not change". As planned it proves nothing: `pg_monitor` cannot signal `app_user`'s sessions, so `pg_terminate_backend` would fail with a permission error even if EXPLAIN did execute it, and the test passes either way.
- **How it was caught:** review of the plan in the second Claude session, before any code.
- **My decision:** approved the plan with that change. The tests use a helper session that `agent_ro` may signal, and each has a positive control: the same call run directly does take effect.
- **Evidence:** commit `cdea948`, `tests/test_mcp_safety.py` (`test_explain_does_not_execute_pg_terminate_backend`, `test_positive_control_direct_pg_terminate_backend_kills_helper`, `test_explain_does_not_execute_set_config`, `test_positive_control_direct_set_config_changes_setting`).

### 2. README draft: claims about my own work that were not true
- **What the agent did:** the first README draft said in the first person that I had reviewed the diff and output, that I had verified the demo answers and checked REVOKE on PostgreSQL 16, and it attributed an 83-character runbook excerpt to the demo. In fact a second Claude session did the review, Claude Code ran the checks at my request, and the 83 came from re-running the tool, not from the demo files.
- **How it was caught:** review of the README in the second Claude session.
- **My decision:** the sentences were rewritten to say who did what.
- **Evidence:** not visible in git, because the README is committed after the fix; the final wording is in README.md ("The loop", "Checked against the database").

## Problems the agent reported itself (not my catches)

- **`env_file` passed the whole `.env` into the app container.** The plan proposed it, and my own review prompt said the key should reach the container through `env_file`. In its phase 3 report the agent flagged that a new secret added to `.env` would reach the container. Replaced by an explicit `environment:` allowlist. Evidence: `3f24220`, `docker-compose.yml`, `tests/test_compose.py` (`test_app_has_no_env_file`, `test_app_environment_is_an_allowlist`).
- **`started_at` held the end time of a run.** The column was filled by `DEFAULT now()`. The agent noticed it while checking its own work and fixed it before reporting. Evidence: `3f24220`, `agent/loop.py`, `agent/telemetry.py`. There is no regression test for it.
- **`pg_stats` leaked sample values of PII columns.** While answering my security review, the agent reported that table-level SELECT would let `agent_ro` read real values from `pg_stats`. I decided on column-level grants and a test. Evidence: `d5a656f`, `db/init/03_roles.sql`, `tests/test_roles.py` (`test_agent_ro_cannot_see_pii_in_pg_stats`).
