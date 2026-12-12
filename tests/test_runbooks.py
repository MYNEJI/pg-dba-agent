"""Runbooks (runbooks/*.md), the loader (kb/load_runbooks.py) and search_runbooks.

Every SQL block must parse; every block under "How to confirm (SQL)" must also run on the
real PostgreSQL 16 as agent_ro, in a read-only transaction that is rolled back, unless it
is marked `<!-- no-exec: <reason> -->` on the line above.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pglast
import psycopg
import pytest
from psycopg.rows import dict_row

from kb.load_runbooks import (
    REQUIRED_SECTIONS,
    RUNBOOKS_DIR,
    Runbook,
    RunbookError,
    parse_runbook,
    read_runbooks,
    sync,
)
from mcp_server.tools.runbooks import collect_runbooks, search_runbooks
from tests.conftest import connect

CONFIRM = "How to confirm (SQL)"
NO_EXEC_RE = re.compile(r"^<!-- no-exec: (.+) -->$")


@dataclass(frozen=True)
class SqlBlock:
    runbook: str
    section: str
    line: int
    sql: str
    no_exec_reason: str | None

    def __str__(self) -> str:
        return f"{self.runbook}:{self.line} ({self.section})"


def sql_blocks(path: Path) -> list[SqlBlock]:
    blocks: list[SqlBlock] = []
    section = ""
    lines = path.read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("## "):
            section = line[3:].strip()
        if line.strip() == "```sql":
            start = i + 1
            end = lines.index("```", start)
            previous = next((x.strip() for x in reversed(lines[:i]) if x.strip()), "")
            marker = NO_EXEC_RE.match(previous)
            blocks.append(
                SqlBlock(
                    runbook=path.name,
                    section=section,
                    line=start + 1,
                    sql="\n".join(lines[start:end]),
                    no_exec_reason=marker.group(1) if marker else None,
                )
            )
            i = end
        i += 1
    return blocks


ALL_BLOCKS = [b for p in sorted(RUNBOOKS_DIR.glob("*.md")) for b in sql_blocks(p)]
CONFIRM_BLOCKS = [b for b in ALL_BLOCKS if b.section == CONFIRM]


@pytest.fixture(scope="module")
def loaded() -> None:
    """Make kb.runbooks match the files (what the kb-loader service does at startup)."""
    with connect("APP_DATABASE_URL") as conn:
        sync(conn, read_runbooks())


# --- Runbook files ---------------------------------------------------------------------------


def test_twelve_runbooks_with_required_sections() -> None:
    runbooks = read_runbooks()  # raises RunbookError on a missing or extra section
    assert len(runbooks) == 12
    assert len({rb.title for rb in runbooks}) == 12


def test_every_runbook_has_confirm_and_fix_sql() -> None:
    for path in sorted(RUNBOOKS_DIR.glob("*.md")):
        sections = {b.section for b in sql_blocks(path)}
        assert {CONFIRM, "Fix"} <= sections, path.name


def test_parse_runbook_rejects_bad_shape(tmp_path: Path) -> None:
    body = "".join(f"## {s}\n\ntext\n\n" for s in REQUIRED_SECTIONS)
    good = tmp_path / "good-one.md"
    good.write_text("# Title\n\n" + body, encoding="utf-8")
    assert parse_runbook(good) == Runbook("good-one", "Title", body.strip() + "\n")

    no_title = tmp_path / "no-title.md"
    no_title.write_text(body, encoding="utf-8")
    with pytest.raises(RunbookError, match="first line"):
        parse_runbook(no_title)

    missing = tmp_path / "missing-fix.md"
    missing.write_text("# T\n\n" + body.replace("## Fix\n", "## Remedy\n"), encoding="utf-8")
    with pytest.raises(RunbookError, match="sections"):
        parse_runbook(missing)

    bad_slug = tmp_path / "Bad_Name.md"
    bad_slug.write_text("# T\n\n" + body, encoding="utf-8")
    with pytest.raises(RunbookError, match="slug"):
        parse_runbook(bad_slug)


@pytest.mark.parametrize("block", ALL_BLOCKS, ids=str)
def test_sql_block_parses(block: SqlBlock) -> None:
    assert pglast.split(block.sql), f"{block}: empty SQL block"


def test_no_exec_marker_only_in_confirm_sections() -> None:
    misplaced = [str(b) for b in ALL_BLOCKS if b.no_exec_reason and b.section != CONFIRM]
    assert not misplaced


@pytest.mark.parametrize("block", CONFIRM_BLOCKS, ids=str)
def test_confirm_sql_runs_as_agent_ro(block: SqlBlock, agent_ro: psycopg.Connection) -> None:
    """Fails if a confirm block neither runs nor carries an explicit no-exec marker."""
    if block.no_exec_reason:
        pytest.skip(f"marked no-exec: {block.no_exec_reason}")
    with agent_ro.transaction(force_rollback=True):
        agent_ro.execute("SET TRANSACTION READ ONLY")
        for statement in pglast.split(block.sql):
            try:
                agent_ro.execute(statement)
            except psycopg.Error as exc:
                pytest.fail(f"{block}: {statement[:80]!r} failed as agent_ro: {exc}")


# --- Loader ----------------------------------------------------------------------------------


def test_loader_is_idempotent(loaded: None, app_user: psycopg.Connection) -> None:
    result = sync(app_user, read_runbooks())
    assert result.inserted == result.updated == result.deleted == []
    assert len(result.unchanged) == 12


def test_loader_inserts_updates_and_deletes(loaded: None, app_user: psycopg.Connection) -> None:
    runbooks = read_runbooks()
    changed = Runbook(runbooks[0].slug, runbooks[0].title, runbooks[0].body + "\nextra\n")
    new = Runbook("test-only-runbook", "Test only", "## Symptoms\n\nnone\n")
    wanted = [changed, *runbooks[2:], new]  # runbooks[1] is gone

    with app_user.transaction(force_rollback=True):  # the live table is left as it was
        result = sync(app_user, wanted)
        assert result.inserted == ["test-only-runbook"]
        assert result.updated == [changed.slug]
        assert result.deleted == [runbooks[1].slug]
        rows = dict(app_user.execute("SELECT slug, body FROM kb.runbooks").fetchall())
        assert rows[changed.slug] == changed.body
        assert set(rows) == {rb.slug for rb in wanted}

    assert len(sync(app_user, runbooks).unchanged) == 12


def test_table_shape_no_tsvector_no_extra_index(loaded: None, agent_ro: psycopg.Connection) -> None:
    columns = agent_ro.execute(
        """
        SELECT attname, format_type(atttypid, atttypmod)
        FROM pg_attribute
        WHERE attrelid = 'kb.runbooks'::regclass AND attnum > 0 AND NOT attisdropped
        ORDER BY attnum
        """
    ).fetchall()
    assert columns == [("slug", "text"), ("title", "text"), ("body", "text")]
    indexes = agent_ro.execute(
        "SELECT indexrelid::regclass::text FROM pg_index WHERE indrelid = 'kb.runbooks'::regclass"
    ).fetchall()
    assert indexes == [("kb.runbooks_pkey",)]


def test_agent_ro_reads_but_cannot_write_runbooks(
    loaded: None, agent_ro: psycopg.Connection
) -> None:
    (count,) = agent_ro.execute("SELECT count(*) FROM kb.runbooks").fetchone()
    assert count == 12
    # Switch the read-only guardrail off first, so the failure proves the missing privilege.
    agent_ro.execute("SET default_transaction_read_only = off")
    with pytest.raises(psycopg.errors.InsufficientPrivilege):
        agent_ro.execute("INSERT INTO kb.runbooks VALUES ('x', 'x', 'x')")


# --- search_runbooks (deferred from phase 2a) ------------------------------------------------

# The example queries from the tool description, and the problem each seeded issue needs.
SEARCH_CASES = [
    ("missing index sequential scan", "missing-index"),
    ("idle in transaction blocking lock", "idle-in-transaction"),
    ("table bloat vacuum", "table-bloat-vacuum"),
    ("duplicate index", "unused-duplicate-indexes"),
    ("excessive privileges", "least-privilege"),
    ("inherited privileges role membership", "least-privilege"),
    ("pg_stat_statements total time", "slow-query-triage"),
    ("create index concurrently", "safe-index-creation"),
    ("too many connections", "connection-saturation"),
    ("autovacuum scale factor", "autovacuum-tuning"),
    ("statement_timeout cancel long running", "long-running-queries"),
    ("explain plan nested loop", "reading-explain-plans"),
]


@pytest.mark.parametrize(("query", "slug"), SEARCH_CASES)
def test_search_runbooks_top_hit(loaded: None, query: str, slug: str) -> None:
    out = search_runbooks(query)
    assert out.status == "ok"
    assert out.results[0].slug == slug, [r.slug for r in out.results]
    assert 1 <= len(out.results) <= 3
    assert out.results[0].excerpt.strip()


def test_search_runbooks_excerpt_marks_matched_words(loaded: None) -> None:
    out = search_runbooks("wraparound")
    assert out.results[0].slug in {"autovacuum-tuning", "table-bloat-vacuum"}
    assert "<b>wraparound</b>" in out.results[0].excerpt


def test_search_runbooks_phrase_and_exclusion(loaded: None) -> None:
    with_bloat = {r.slug for r in search_runbooks("vacuum").results}
    assert "table-bloat-vacuum" in with_bloat
    without = {r.slug for r in search_runbooks("vacuum -bloat").results}
    assert without and "table-bloat-vacuum" not in without and "autovacuum-tuning" not in without

    phrase = search_runbooks('"too many clients"')
    assert [r.slug for r in phrase.results] == ["connection-saturation"]


def test_search_runbooks_no_match(loaded: None) -> None:
    out = search_runbooks("kubernetes helm chart")
    assert out.status == "no_match"
    assert out.results == []


@pytest.fixture
def runbooks_hidden(app_user: psycopg.Connection) -> Iterator[psycopg.Connection]:
    """kb.runbooks renamed inside a transaction that is rolled back: the not-loaded state,
    seen from that same session, without touching the live table."""
    app_user.row_factory = dict_row  # what mcp_server.db.tool_connection uses
    with app_user.transaction(force_rollback=True):
        app_user.execute("SET LOCAL lock_timeout = '2s'")
        app_user.execute("ALTER TABLE kb.runbooks RENAME TO runbooks_hidden_by_test")
        yield app_user


def test_search_runbooks_not_loaded(loaded: None, runbooks_hidden: psycopg.Connection) -> None:
    out = collect_runbooks(runbooks_hidden, "missing index")
    assert out.status == "not_loaded"
    assert "runbook index not loaded" in out.message
    assert out.results == []
