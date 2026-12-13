"""object_privileges: who can do what on one table, and why.

Reads the ACLs directly (pg_class.relacl, pg_attribute.attacl), not
information_schema.role_table_grants: the latter only shows grants the current role is
involved in, so it would hide most grants from agent_ro.
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass

import psycopg
from mcp.server.mcpserver.exceptions import ToolError
from pydantic import BaseModel

from mcp_server.db import tool_connection
from mcp_server.truncate import MAX_ROWS, ToolOutput, fit_to_size, note_row_limit

# Column list in the output: names and types only, at most this many.
MAX_COLUMNS = 100
# PostgreSQL 16 table privileges.
TABLE_PRIVILEGES = ["SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER"]
PUBLIC_OID = 0
# Predefined roles that grant privileges without an ACL entry.
PREDEFINED_GRANTS = {
    "pg_read_all_data": {"SELECT"},
    "pg_write_all_data": {"INSERT", "UPDATE", "DELETE"},
}


class AclEntry(BaseModel):
    grantee: str
    privilege: str
    grantor: str
    grantable: bool


class ColumnAclEntry(AclEntry):
    column: str


class Privilege(BaseModel):
    privilege: str
    source: str  # superuser | owner | direct grant | PUBLIC | inherited via <role path> | ...


class ColumnPrivilege(Privilege):
    column: str


class RolePrivileges(BaseModel):
    role: str
    can_login: bool
    is_superuser: bool
    has_schema_usage: bool
    table_privileges: list[Privilege]
    column_privileges: list[ColumnPrivilege]


class Column(BaseModel):
    name: str
    type: str


class ObjectPrivilegesOutput(ToolOutput):
    table: str
    owner: str
    columns: list[Column]  # every column of the table (catalog only, no data)
    columns_truncated: bool = False
    table_acl: list[AclEntry]
    column_acl: list[ColumnAclEntry]
    roles: list[RolePrivileges]


TARGET_SQL = """
    SELECT c.oid, c.relnamespace, c.relowner, c.relowner::regrole::text AS owner
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
    WHERE n.nspname = %(schema)s AND c.relname = %(table)s
      AND c.relkind IN ('r', 'p', 'v', 'm', 'f')
"""
ROLES_SQL = """
    SELECT r.oid, r.rolname, r.rolsuper, r.rolcanlogin,
           array(SELECT p FROM unnest(%(privileges)s::text[]) AS p
                 WHERE has_table_privilege(r.oid, %(rel)s, p)) AS effective,
           has_schema_privilege(r.oid, %(nsp)s, 'USAGE') AS schema_usage
    FROM pg_roles r
    ORDER BY r.rolname
"""
MEMBERSHIP_SQL = "SELECT member, roleid FROM pg_auth_members WHERE inherit_option"
TABLE_ACL_SQL = """
    SELECT a.grantee, a.privilege_type AS privilege, a.grantor::regrole::text AS grantor,
           a.is_grantable AS grantable
    FROM pg_class c, aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) AS a
    WHERE c.oid = %(rel)s
    ORDER BY a.grantee, a.privilege_type
"""
# Names and types from the catalog: no data, no pg_stats, no defaults.
COLUMNS_SQL = """
    SELECT att.attname AS name, format_type(att.atttypid, att.atttypmod) AS type,
           count(*) OVER () AS total
    FROM pg_attribute att
    WHERE att.attrelid = %(rel)s AND att.attnum > 0 AND NOT att.attisdropped
    ORDER BY att.attnum
    LIMIT %(limit)s
"""
COLUMN_ACL_SQL = """
    SELECT att.attname AS column, a.grantee, a.privilege_type AS privilege,
           a.grantor::regrole::text AS grantor, a.is_grantable AS grantable
    FROM pg_attribute att, aclexplode(att.attacl) AS a
    WHERE att.attrelid = %(rel)s AND att.attnum > 0 AND NOT att.attisdropped
    ORDER BY att.attnum, a.grantee, a.privilege_type
"""


def inherited_roles(role: int, edges: dict[int, list[int]]) -> list[tuple[int, list[int]]]:
    """Roles whose privileges `role` inherits, nearest first, each with the path to it."""
    found: list[tuple[int, list[int]]] = []
    seen = {role}
    queue = deque([(role, [])])
    while queue:
        current, path = queue.popleft()
        for parent in edges.get(current, []):
            if parent not in seen:
                seen.add(parent)
                found.append((parent, [*path, parent]))
                queue.append((parent, [*path, parent]))
    return found


@dataclass(frozen=True)
class AclFacts:
    owner: int
    direct: frozenset[tuple[int, str]]  # (grantee oid, privilege) from the table ACL
    names: dict[int, str]


@dataclass(frozen=True)
class RoleFacts:
    oid: int
    name: str
    is_superuser: bool


def table_privilege_source(
    role: RoleFacts, privilege: str, ancestors: list[tuple[int, list[int]]], acl: AclFacts
) -> str:
    """Why `role` has `privilege` on the table (it is known to have it)."""

    def via(path: list[int]) -> str:
        return "inherited via " + " -> ".join(acl.names.get(oid, str(oid)) for oid in path)

    if role.is_superuser:
        return "superuser"
    if role.oid == acl.owner:
        return "owner"
    if (role.oid, privilege) in acl.direct:
        return "direct grant"
    for parent, path in ancestors:
        if parent == acl.owner:
            return via(path) + " (table owner)"
        if (parent, privilege) in acl.direct:
            return via(path)
        if privilege in PREDEFINED_GRANTS.get(acl.names.get(parent, ""), set()):
            return via(path) + " (predefined role)"
    if privilege in PREDEFINED_GRANTS.get(role.name, set()):
        return "predefined role"
    if (PUBLIC_OID, privilege) in acl.direct:
        return "PUBLIC"
    return "inherited (source not identified)"


def column_privilege_source(
    role: int, grantee: int, ancestors: list[tuple[int, list[int]]], names: dict[int, str]
) -> str | None:
    """Why `role` has a column grant made to `grantee`; None if it does not have it."""
    if grantee == role:
        return "direct grant"
    if grantee == PUBLIC_OID:
        return "PUBLIC"
    for parent, path in ancestors:
        if parent == grantee:
            return "inherited via " + " -> ".join(names.get(o, str(o)) for o in path)
    return None


def collect_object_privileges(
    conn: psycopg.Connection, schema: str, table: str
) -> ObjectPrivilegesOutput:
    target = conn.execute(TARGET_SQL, {"schema": schema, "table": table}).fetchone()
    if target is None:
        raise ToolError(f"table {schema}.{table} does not exist")
    rel, owner_oid = target["oid"], target["relowner"]

    roles = conn.execute(
        ROLES_SQL, {"privileges": TABLE_PRIVILEGES, "rel": rel, "nsp": target["relnamespace"]}
    ).fetchall()
    names: dict[int, str] = {r["oid"]: r["rolname"] for r in roles} | {PUBLIC_OID: "PUBLIC"}
    edges: dict[int, list[int]] = {}
    for row in conn.execute(MEMBERSHIP_SQL).fetchall():
        edges.setdefault(row["member"], []).append(row["roleid"])
    table_acl = conn.execute(TABLE_ACL_SQL, {"rel": rel}).fetchall()
    column_acl = conn.execute(COLUMN_ACL_SQL, {"rel": rel}).fetchall()
    columns = conn.execute(COLUMNS_SQL, {"rel": rel, "limit": MAX_COLUMNS}).fetchall()
    total_columns = columns[0]["total"] if columns else 0

    acl = AclFacts(
        owner=owner_oid,
        direct=frozenset((e["grantee"], e["privilege"]) for e in table_acl),
        names=names,
    )

    result: list[RolePrivileges] = []
    for role in roles:
        facts = RoleFacts(role["oid"], role["rolname"], role["rolsuper"])
        ancestors = inherited_roles(role["oid"], edges)
        column_privileges = [
            ColumnPrivilege(column=e["column"], privilege=e["privilege"], source=source)
            for e in column_acl
            if (source := column_privilege_source(facts.oid, e["grantee"], ancestors, names))
        ]
        table_privileges = [
            Privilege(privilege=p, source=table_privilege_source(facts, p, ancestors, acl))
            for p in role["effective"]
        ]
        if not table_privileges and not column_privileges:
            continue
        result.append(
            RolePrivileges(
                role=role["rolname"],
                can_login=role["rolcanlogin"],
                is_superuser=role["rolsuper"],
                has_schema_usage=role["schema_usage"],
                table_privileges=table_privileges,
                column_privileges=column_privileges,
            )
        )

    out = ObjectPrivilegesOutput(
        table=f"{schema}.{table}",
        owner=target["owner"],
        columns=[Column(name=c["name"], type=c["type"]) for c in columns],
        columns_truncated=total_columns > len(columns),
        table_acl=[
            AclEntry(**e | {"grantee": names.get(e["grantee"], str(e["grantee"]))})
            for e in table_acl
        ],
        column_acl=[
            ColumnAclEntry(**e | {"grantee": names.get(e["grantee"], str(e["grantee"]))})
            for e in column_acl
        ],
        roles=result[:MAX_ROWS],
        notes=[
            "roles: every role with an effective privilege on the table (has_table_privilege, "
            "so inheritance through role membership is included) and where it comes from. "
            "Column privileges come from column-level grants (pg_attribute.attacl).",
            "A role also needs USAGE on the schema (has_schema_usage) to reach the table.",
            "Superusers bypass all checks.",
            "columns: every column of the table with its type (from the catalog, no data); "
            "a column without a column-level grant is readable only through table privileges.",
        ],
    )
    note_row_limit(out, len(out.roles), len(result), "roles")
    note_row_limit(out, len(out.columns), total_columns, "columns")
    return fit_to_size(out, ("roles", "column_acl", "table_acl"))


def object_privileges(schema: str, table: str) -> ObjectPrivilegesOutput:
    """Who has privileges on one table, which ones, and where each comes from.

    Lists the raw table ACL and column-level ACL (grantee, privilege, grantor), then every
    role with an effective privilege: SELECT/INSERT/UPDATE/DELETE/TRUNCATE/REFERENCES/
    TRIGGER on the table, column-level privileges, and the source of each (superuser,
    owner, direct grant, "inherited via <role>" through role membership, PUBLIC). Use it
    for "who can read/change table X?" and to spot over-privileged roles (for example ALL
    on a table with personal data), including roles that get access only by membership.
    Also lists every column of the table with its type (names only, no data), so column
    grants can be checked against columns that hold personal data.
    """
    with tool_connection() as conn:
        return collect_object_privileges(conn, schema, table)
