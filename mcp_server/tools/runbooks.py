"""search_runbooks: full-text search over kb.runbooks (slug, title, body).

The tsvector is computed on the fly: there are only a dozen runbooks, so a stored column
and a GIN index would add schema without a measurable gain.
"""

from __future__ import annotations

from typing import Literal

import psycopg
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel

from mcp_server.db import short_error, tool_connection
from mcp_server.truncate import ToolOutput, fit_to_size

TOP_N = 3


class RunbookHit(BaseModel):
    slug: str
    title: str
    rank: float
    excerpt: str


class RunbooksOutput(ToolOutput):
    status: Literal["ok", "no_match", "not_loaded"]
    message: str
    results: list[RunbookHit]


SEARCH_SQL = """
    WITH q AS (SELECT websearch_to_tsquery('english', %(query)s) AS q)
    SELECT r.slug, r.title,
           round(ts_rank(d.doc, q.q)::numeric, 4)::float8 AS rank,
           ts_headline('english', r.body, q.q,
                       'MaxFragments=2, MaxWords=40, MinWords=15, FragmentDelimiter=" ... "')
               AS excerpt
    FROM kb.runbooks r
    CROSS JOIN q
    CROSS JOIN LATERAL (
        SELECT setweight(to_tsvector('english', r.title), 'A')
               || to_tsvector('english', r.body) AS doc
    ) d
    WHERE d.doc @@ q.q
    ORDER BY rank DESC, r.slug
    LIMIT %(limit)s
"""


def collect_runbooks(conn: psycopg.Connection, query: str) -> RunbooksOutput:
    if not query.strip():
        raise ToolError("query is empty")
    (loaded,) = conn.execute("SELECT to_regclass('kb.runbooks') IS NOT NULL").fetchone().values()
    if not loaded:
        return RunbooksOutput(
            status="not_loaded",
            message="runbook index not loaded: kb.runbooks does not exist yet. "
            "Answer from the database evidence alone and say that no runbook was available.",
            results=[],
        )
    try:
        rows = conn.execute(SEARCH_SQL, {"query": query, "limit": TOP_N}).fetchall()
    except psycopg.errors.UndefinedColumn as exc:
        raise ToolError(f"kb.runbooks has an unexpected schema: {short_error(exc)}") from exc
    if not rows:
        return RunbooksOutput(
            status="no_match", message=f"no runbook matches {query!r}", results=[]
        )
    out = RunbooksOutput(
        status="ok",
        message=f"top {len(rows)} runbooks for {query!r}",
        results=[RunbookHit(**row) for row in rows],
    )
    return fit_to_size(out, ("results",))


def search_runbooks(query: str) -> RunbooksOutput:
    """Full-text search over the DBA runbooks (kb.runbooks). Returns the top 3 matches with
    slug, title, rank and an excerpt around the matched words.

    Use it after you have evidence from the database, to find the recommended fix for the
    problem you found. Search with the problem's terms, e.g. "missing index sequential
    scan", "idle in transaction blocking lock", "table bloat vacuum", "duplicate index",
    "excessive privileges". Supports quoted phrases and -exclusions.
    """
    with tool_connection() as conn:
        return collect_runbooks(conn, query)
