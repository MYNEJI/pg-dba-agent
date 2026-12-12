"""Limits on what a tool returns to the model: rows, characters, and query text."""

from __future__ import annotations

from pydantic import BaseModel

MAX_ROWS = 50
MAX_OUTPUT_CHARS = 16_000
MAX_QUERY_CHARS = 500


class ToolOutput(BaseModel):
    """Fields every tool output carries. `truncated` says that something was cut."""

    truncated: bool = False
    notes: list[str] = []


def clip_query(text: str | None) -> tuple[str | None, bool]:
    """Query text cut to MAX_QUERY_CHARS. Returns (text, was_cut)."""
    if text is None or len(text) <= MAX_QUERY_CHARS:
        return text, False
    return text[:MAX_QUERY_CHARS], True


def note_row_limit(output: ToolOutput, shown: int, total: int, what: str) -> None:
    if total > shown:
        output.truncated = True
        output.notes.append(f"{what}: showing {shown} of {total} rows (row limit).")


def fit_to_size[M: ToolOutput](output: M, list_fields: tuple[str, ...]) -> M:
    """Drop rows from the end of the longest list until the JSON fits MAX_OUTPUT_CHARS."""
    dropped = 0
    while len(output.model_dump_json()) > MAX_OUTPUT_CHARS:
        longest = max(list_fields, key=lambda name: len(getattr(output, name)))
        rows = getattr(output, longest)
        if not rows:
            break
        rows.pop()
        dropped += 1
    if dropped:
        output.truncated = True
        output.notes.append(
            f"Output cut to {MAX_OUTPUT_CHARS} characters: {dropped} more rows not shown."
        )
    return output


def clip_text(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit], True
