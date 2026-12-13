# Excessive privileges and least privilege

## Symptoms

- "Who can read the customers table?" and the answer includes reporting or BI roles with
  `ALL` (INSERT, UPDATE, DELETE, TRUNCATE) on a table with personal data.
- A role that is not in the table's ACL at all still has access: it is a member of a
  role that has it (inherited privileges through role membership).
- Grants made with `GRANT ALL` "to make the error go away".

## How to confirm (SQL)

Direct grants on a table, from the ACL (replace the table name). Do not use
`information_schema.role_table_grants`: it only shows grants the current role is
involved in.

```sql
SELECT acl.grantee::regrole AS grantee, acl.privilege_type,
       acl.grantor::regrole AS grantor, acl.is_grantable
FROM pg_class c, aclexplode(c.relacl) acl
WHERE c.oid = 'shop.customers'::regclass
ORDER BY 1, 2;
```

Column-level grants (a role may read some columns only):

```sql
SELECT a.attname AS column_name, acl.grantee::regrole AS grantee, acl.privilege_type
FROM pg_attribute a, aclexplode(a.attacl) acl
WHERE a.attrelid = 'shop.customers'::regclass AND a.attacl IS NOT NULL
ORDER BY 1, 2;
```

Effective privileges of every role, including inherited ones:

```sql
SELECT r.rolname, p.privilege,
       has_table_privilege(r.oid, 'shop.customers', p.privilege) AS has_it
FROM pg_roles r
CROSS JOIN unnest(ARRAY['SELECT', 'INSERT', 'UPDATE', 'DELETE', 'TRUNCATE']) AS p(privilege)
WHERE r.rolname NOT LIKE 'pg\_%'
  AND has_table_privilege(r.oid, 'shop.customers', p.privilege)
ORDER BY 1, 2;
```

Where an inherited privilege comes from (role membership):

```sql
SELECT m.member::regrole AS member, m.roleid::regrole AS member_of,
       m.inherit_option, m.admin_option
FROM pg_auth_members m
WHERE m.member = 'bi_user'::regrole;
```

A role with a privilege in the effective list but no row in the ACL got it by
membership, as owner, or as superuser.

## Fix

Run manually after review. Revoke everything, then grant only what the role needs, on
non-PII columns:

```sql
REVOKE ALL ON shop.customers FROM analyst;
GRANT SELECT (id, country, created_at) ON shop.customers TO analyst;
```

Revoking from the parent role also removes what members inherit. Then review the
membership itself:

```sql
REVOKE analyst FROM bi_user;
```

- Grant privileges to group roles (NOLOGIN) and membership to login roles, so access is
  reviewed in one place.
- For PII, prefer column grants or a view without the PII columns.

## Risks / what NOT to do

- `GRANT` and `REVOKE` only change privilege entries: they take no table lock and do not
  block queries on the table. The risk is functional: statements from the affected roles,
  and from roles that inherit from them, start failing with "permission denied".
- Find out which reports and jobs use the role before revoking: a column grant breaks
  `SELECT *` immediately.
- Do not grant `SUPERUSER`, `BYPASSRLS` or `pg_write_all_data` to fix a permission error.
  Grant the specific privilege on the specific object.
- Do not check only the table ACL: inherited access through membership is invisible there.
- Do not forget `ALTER DEFAULT PRIVILEGES`: new tables may get broad grants automatically.
- `REVOKE ... FROM PUBLIC` affects every role; check what depended on it.
