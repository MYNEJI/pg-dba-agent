"""Validation of explain_query input with the Postgres parser (pglast).

Accepted: exactly one plain SELECT. Rejected anywhere in the tree: any statement other
than SELECT (so DML/DDL, EXPLAIN, and data-modifying CTEs such as
`WITH x AS (DELETE ...) SELECT ...`), `SELECT ... INTO`, and locking clauses
(`FOR UPDATE`, `FOR SHARE`, ...).

What we send to Postgres is not the model's text but SQL deparsed from the validated
tree: comments, trailing semicolons and anything the parser did not turn into the one
SELECT are gone.

Function calls are deliberately NOT filtered (no denylist of pg_terminate_backend,
set_config, ...). Plain EXPLAIN plans a query without executing it, so no function in
the select list runs; tests/test_mcp_safety.py proves this with a positive control. A
denylist would be incomplete by nature and would make that test pass for the wrong reason.
"""

from __future__ import annotations

from dataclasses import dataclass

import pglast
from pglast import ast
from pglast.parser import ParseError
from pglast.stream import RawStream


class RejectedQuery(ValueError):
    """The input is not exactly one plain SELECT."""


@dataclass(frozen=True)
class ValidatedSelect:
    sql: str  # deparsed from the validated tree
    has_parameters: bool  # contains $1, $2, ... (needs EXPLAIN GENERIC_PLAN)


def _walk(node: object) -> list[ast.Node]:
    """Every AST node below (and including) `node`."""
    found: list[ast.Node] = []
    stack = [node]
    while stack:
        item = stack.pop()
        if isinstance(item, ast.Node):
            found.append(item)
            stack.extend(getattr(item, name, None) for name in item.__slots__)
        elif isinstance(item, tuple | list):
            stack.extend(item)
    return found


def validate_select(text: str) -> ValidatedSelect:
    try:
        statements = pglast.parse_sql(text)
    except ParseError as exc:
        raise RejectedQuery(f"not valid SQL: {exc}") from exc

    if len(statements) != 1:
        raise RejectedQuery(f"expected exactly one statement, got {len(statements)}")
    top = statements[0].stmt
    if not isinstance(top, ast.SelectStmt):
        raise RejectedQuery(
            f"only a plain SELECT is allowed, got {type(top).__name__}"
            " (EXPLAIN is added by the tool; do not include EXPLAIN or ANALYZE)"
        )

    has_parameters = False
    for node in _walk(top):
        if isinstance(node, ast.ParamRef):
            has_parameters = True
        elif isinstance(node, ast.SelectStmt):
            if node.intoClause is not None:
                raise RejectedQuery("SELECT ... INTO is not allowed (it creates a table)")
            if node.lockingClause:
                raise RejectedQuery("locking clauses (FOR UPDATE / FOR SHARE) are not allowed")
        elif type(node).__name__.endswith("Stmt"):
            # Only SelectStmt may appear; anything else (InsertStmt, UpdateStmt, DeleteStmt,
            # MergeStmt inside a CTE, ...) is a data-modifying or utility statement.
            raise RejectedQuery(
                f"{type(node).__name__} inside the query is not allowed"
                " (data-modifying CTEs are rejected)"
            )

    return ValidatedSelect(sql=RawStream()(top), has_parameters=has_parameters)
