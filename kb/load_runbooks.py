"""Load runbooks/*.md into kb.runbooks (slug, title, body). Idempotent.

Runs as app_user (owner of schema kb), once at startup as the `kb-loader` compose service,
or by hand: `uv run --env-file .env python -m kb.load_runbooks`.

The table mirrors the folder: new files are inserted, changed ones updated, unchanged ones
left alone, and rows whose file is gone are deleted. All in one transaction.
No tsvector column and no GIN index: search_runbooks computes the tsvector on the fly.

agent_ro gets SELECT on the table through the default privileges in db/init/03_roles.sql.
"""

from __future__ import annotations

import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path

import psycopg

RUNBOOKS_DIR = Path(__file__).resolve().parent.parent / "runbooks"
REQUIRED_SECTIONS = ("Symptoms", "How to confirm (SQL)", "Fix", "Risks / what NOT to do")
SLUG_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")

CREATE_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS kb.runbooks (
        slug  text PRIMARY KEY,
        title text NOT NULL,
        body  text NOT NULL
    )
"""


class RunbookError(ValueError):
    """A runbook file does not have the expected shape."""


@dataclass(frozen=True)
class Runbook:
    slug: str
    title: str
    body: str


@dataclass(frozen=True)
class SyncResult:
    inserted: list[str]
    updated: list[str]
    unchanged: list[str]
    deleted: list[str]

    def summary(self) -> str:
        return (
            f"inserted={len(self.inserted)} updated={len(self.updated)} "
            f"unchanged={len(self.unchanged)} deleted={len(self.deleted)}"
        )


def parse_runbook(path: Path) -> Runbook:
    """Slug from the file name, title from the first line (`# Title`), body is the rest."""
    slug = path.stem
    if not SLUG_RE.match(slug):
        raise RunbookError(f"{path.name}: file name must be a lowercase-hyphenated slug")
    text = path.read_text(encoding="utf-8").replace("\r\n", "\n")
    first_line, _, rest = text.partition("\n")
    if not first_line.startswith("# "):
        raise RunbookError(f"{path.name}: first line must be '# <title>'")
    headings = re.findall(r"^## (.+?)\s*$", rest, flags=re.MULTILINE)
    if headings != list(REQUIRED_SECTIONS):
        raise RunbookError(
            f"{path.name}: sections must be exactly {list(REQUIRED_SECTIONS)}, got {headings}"
        )
    return Runbook(slug=slug, title=first_line[2:].strip(), body=rest.strip() + "\n")


def read_runbooks(directory: Path = RUNBOOKS_DIR) -> list[Runbook]:
    runbooks = [parse_runbook(p) for p in sorted(directory.glob("*.md"))]
    if not runbooks:
        raise RunbookError(f"no runbooks found in {directory}")
    return runbooks


def sync(conn: psycopg.Connection, runbooks: list[Runbook]) -> SyncResult:
    """Make kb.runbooks match `runbooks` exactly, in one transaction."""
    with conn.transaction():
        conn.execute(CREATE_TABLE_SQL)
        existing = {
            slug: (title, body)
            for slug, title, body in conn.execute("SELECT slug, title, body FROM kb.runbooks")
        }
        inserted, updated, unchanged = [], [], []
        for rb in runbooks:
            current = existing.get(rb.slug)
            if current == (rb.title, rb.body):
                unchanged.append(rb.slug)
                continue
            conn.execute(
                """
                INSERT INTO kb.runbooks (slug, title, body) VALUES (%s, %s, %s)
                ON CONFLICT (slug) DO UPDATE SET title = EXCLUDED.title, body = EXCLUDED.body
                """,
                (rb.slug, rb.title, rb.body),
            )
            (updated if current else inserted).append(rb.slug)
        wanted = {rb.slug for rb in runbooks}
        deleted = sorted(set(existing) - wanted)
        if deleted:
            conn.execute("DELETE FROM kb.runbooks WHERE slug = ANY(%s)", (deleted,))
    return SyncResult(inserted, updated, unchanged, deleted)


def main() -> int:
    url = os.environ.get("APP_DATABASE_URL")
    if not url:
        print("APP_DATABASE_URL is not set", file=sys.stderr)
        return 2
    runbooks = read_runbooks()
    with psycopg.connect(url, application_name="kb-loader") as conn:
        result = sync(conn, runbooks)
    print(f"kb.runbooks: {len(runbooks)} runbooks loaded ({result.summary()})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
