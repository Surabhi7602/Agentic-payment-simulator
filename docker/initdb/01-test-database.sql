-- Runs once, when the Postgres volume is first created.
-- A separate database for tests, so `make test` never touches your dev data.
CREATE DATABASE wallet_test OWNER wallet;
