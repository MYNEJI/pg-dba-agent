-- 01_schema.sql: schema `shop` and deterministic demo data.
-- Run once by the postgres image (as the bootstrap superuser) on an empty data directory.
-- Ownership moves to app_user in 03_roles.sql.

\set ON_ERROR_STOP on

CREATE EXTENSION IF NOT EXISTS pg_stat_statements;

-- Deterministic data: one session, one seed, no parallel plans, fixed base timestamp.
SET max_parallel_workers_per_gather = 0;
SET TIME ZONE 'UTC';
SELECT setseed(0.42);

CREATE SCHEMA shop;

CREATE TABLE shop.customers (
    id          integer PRIMARY KEY,
    full_name   text        NOT NULL,
    email       text        NOT NULL UNIQUE,   -- PII
    phone       text        NOT NULL,          -- PII
    country     text        NOT NULL,
    created_at  timestamptz NOT NULL
);

CREATE TABLE shop.products (
    id          integer PRIMARY KEY,
    sku         text          NOT NULL,
    name        text          NOT NULL,
    category    text          NOT NULL,
    price       numeric(10,2) NOT NULL
);

CREATE TABLE shop.orders (
    id           bigint PRIMARY KEY,
    customer_id  integer       NOT NULL REFERENCES shop.customers (id),
    product_id   integer       NOT NULL REFERENCES shop.products (id),
    quantity     integer       NOT NULL,
    amount       numeric(12,2) NOT NULL,
    status       text          NOT NULL,
    created_at   timestamptz   NOT NULL
);

CREATE TABLE shop.events (
    id           bigint PRIMARY KEY,
    customer_id  integer     NOT NULL,
    event_type   text        NOT NULL,
    payload      jsonb       NOT NULL,
    processed    boolean     NOT NULL DEFAULT false,
    created_at   timestamptz NOT NULL
);

-- ~50k customers
INSERT INTO shop.customers (id, full_name, email, phone, country, created_at)
SELECT
    i,
    (ARRAY['Anna','Ben','Chen','Dana','Emil','Fatima','Goran','Hana','Ivan','Julia'])[1 + floor(random() * 10)::int]
        || ' ' ||
    (ARRAY['Smith','Kim','Garcia','Novak','Ivanova','Okafor','Rossi','Tanaka','Muller','Silva'])[1 + floor(random() * 10)::int],
    'customer' || i || '@example.com',
    '+1-555-' || lpad((floor(random() * 10000000))::int::text, 7, '0'),
    (ARRAY['US','DE','FR','KZ','JP','BR','IN','GB'])[1 + floor(random() * 8)::int],
    timestamptz '2024-01-01 00:00:00+00' + random() * interval '700 days'
FROM generate_series(1, 50000) AS i;

-- 1k products
INSERT INTO shop.products (id, sku, name, category, price)
SELECT
    i,
    'SKU-' || lpad(i::text, 6, '0'),
    'Product ' || i,
    (ARRAY['books','electronics','garden','toys','kitchen','sports'])[1 + floor(random() * 6)::int],
    round((5 + random() * 495)::numeric, 2)
FROM generate_series(1, 1000) AS i;

-- ~1M orders
INSERT INTO shop.orders (id, customer_id, product_id, quantity, amount, status, created_at)
SELECT
    i,
    1 + floor(random() * 50000)::int,
    1 + floor(random() * 1000)::int,
    q,
    round((q * (5 + random() * 495))::numeric, 2),
    (ARRAY['new','paid','shipped','delivered','cancelled'])[1 + floor(random() * 5)::int],
    timestamptz '2025-01-01 00:00:00+00' + random() * interval '340 days'
-- The subquery computes the quantity once per row so amount can depend on it.
FROM (SELECT i, 1 + floor(random() * 4)::int AS q
      FROM generate_series(1, 1000000) AS i) AS s;

-- 200k events
INSERT INTO shop.events (id, customer_id, event_type, payload, created_at)
SELECT
    i,
    1 + floor(random() * 50000)::int,
    (ARRAY['page_view','add_to_cart','checkout','login','search'])[1 + floor(random() * 5)::int],
    jsonb_build_object('session', md5(i::text), 'value', floor(random() * 1000)::int),
    timestamptz '2025-06-01 00:00:00+00' + random() * interval '180 days'
FROM generate_series(1, 200000) AS i;

-- Indexes a normal application would have (the problems are in 02_problems.sql).
CREATE INDEX orders_product_id_idx ON shop.orders (product_id);
CREATE INDEX events_customer_id_idx ON shop.events (customer_id);
