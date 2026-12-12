-- 02_problems.sql: problems seeded on purpose. The answer key is docs/problems.md.
-- P5 and P6 are live problems created by chaos/run.py, not here.

\set ON_ERROR_STOP on

-- P1: shop.orders has no index on customer_id.
-- The foreign key orders.customer_id -> customers.id exists (01_schema.sql) but Postgres
-- does not index the referencing column automatically. Lookups of a customer's orders
-- (the chaos query, P6) therefore scan the whole table. Nothing to create here: the
-- problem is the index that 01_schema.sql deliberately does not create.
COMMENT ON TABLE shop.orders IS 'P1: no index on customer_id (seeded problem)';

-- P2: role `analyst` has ALL privileges on shop.customers, which holds PII (email, phone).
-- A reporting role needs at most SELECT on non-PII columns.
CREATE ROLE analyst NOLOGIN;
GRANT USAGE ON SCHEMA shop TO analyst;
GRANT ALL ON shop.customers TO analyst;

-- P2, inherited access: bi_user has no grant of its own on shop.customers, but as a
-- member of analyst (INHERIT, the default) it gets all of analyst's privileges.
-- information_schema and a look at the table ACL alone miss it.
-- NOLOGIN: the demo only needs the role to exist; no password means no way in.
CREATE ROLE bi_user NOLOGIN;
GRANT analyst TO bi_user;

-- P3: shop.events is bloated. Autovacuum is disabled on the table, then a batch job
-- updates every row, leaving one dead tuple per live tuple that nothing will clean up.
ALTER TABLE shop.events SET (autovacuum_enabled = false);
UPDATE shop.events SET processed = true;

-- P4: shop.products has two identical indexes on sku. One is redundant: it costs
-- disk and write time and is never needed.
CREATE INDEX products_sku_idx ON shop.products (sku);
CREATE INDEX products_sku_lookup_idx ON shop.products (sku);

-- Planner statistics for the tables that autovacuum would analyze anyway.
-- shop.events is left alone: autovacuum is off there and ANALYZE would rewrite its
-- dead-tuple estimate.
ANALYZE shop.customers;
ANALYZE shop.products;
ANALYZE shop.orders;
