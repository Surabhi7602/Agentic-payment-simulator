"""Initial schema: ledger tables and supporting tables (PLAN.md §6).

Never edit this file once it has been committed or shared; schema changes go in new migrations.

Revision ID: 0001
Revises:
Create Date: 2026-12-15
"""

from __future__ import annotations

from alembic import op

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None


LEDGER = """
CREATE TABLE accounts (
  id          UUID PRIMARY KEY,
  code        TEXT NOT NULL UNIQUE,              -- e.g. 'user:<uuid>:wallet_available'
  kind        TEXT NOT NULL CHECK (kind IN ('asset','liability','equity','expense')),
  currency    CHAR(3) NOT NULL DEFAULT 'USD',
  owner_id    UUID NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE journal_entries (
  id               UUID PRIMARY KEY,
  idempotency_key  TEXT NOT NULL UNIQUE,
  kind             TEXT NOT NULL,                 -- one of the entry kinds in PLAN.md §6 recipes
  external_ref     TEXT NULL,                     -- pi_..., iauth_..., ipi_...
  description      TEXT NULL,
  created_at       TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX journal_entries_external_ref_idx ON journal_entries (external_ref);
CREATE INDEX journal_entries_created_at_idx ON journal_entries (created_at);

CREATE TABLE postings (
  id            BIGSERIAL PRIMARY KEY,
  entry_id      UUID NOT NULL REFERENCES journal_entries(id),
  account_id    UUID NOT NULL REFERENCES accounts(id),
  amount_minor  BIGINT NOT NULL CHECK (amount_minor <> 0),
  currency      CHAR(3) NOT NULL DEFAULT 'USD'
);
CREATE INDEX postings_account_id_idx ON postings (account_id);
CREATE INDEX postings_entry_id_idx ON postings (entry_id);

-- Each entry sums to zero, checked at commit (deferred), so all postings of an entry are
-- inserted before the check runs.
CREATE FUNCTION check_entry_balanced() RETURNS trigger AS $$
BEGIN
  IF (SELECT COALESCE(SUM(amount_minor), 0) FROM postings WHERE entry_id = NEW.entry_id) <> 0 THEN
    RAISE EXCEPTION 'journal entry % does not balance', NEW.entry_id;
  END IF;
  RETURN NULL;
END $$ LANGUAGE plpgsql;

CREATE CONSTRAINT TRIGGER postings_balanced
  AFTER INSERT ON postings
  DEFERRABLE INITIALLY DEFERRED
  FOR EACH ROW EXECUTE FUNCTION check_entry_balanced();

-- Append-only enforcement.
CREATE FUNCTION forbid_mutation() RETURNS trigger AS $$
BEGIN
  RAISE EXCEPTION '% is append-only', TG_TABLE_NAME;
END $$ LANGUAGE plpgsql;

CREATE TRIGGER no_update_postings BEFORE UPDATE OR DELETE ON postings
  FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
CREATE TRIGGER no_update_entries BEFORE UPDATE OR DELETE ON journal_entries
  FOR EACH ROW EXECUTE FUNCTION forbid_mutation();
"""

SUPPORTING = """
CREATE TABLE users (
  id          UUID PRIMARY KEY,
  name        TEXT NOT NULL,
  created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE agents (
  id                    UUID PRIMARY KEY,
  user_id               UUID NOT NULL REFERENCES users(id),
  name                  TEXT NOT NULL,
  stripe_cardholder_id  TEXT NULL,                 -- set by `cli create-agent-card`
  stripe_card_id        TEXT NULL UNIQUE,          -- one card per agent
  created_at            TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE bank_links (
  id                        UUID PRIMARY KEY,
  user_id                   UUID NOT NULL REFERENCES users(id),
  plaid_item_id             TEXT NOT NULL,
  plaid_account_id          TEXT NOT NULL,
  plaid_access_token        TEXT NOT NULL,         -- sandbox only; never log
  stripe_customer_id        TEXT NULL,
  stripe_payment_method_id  TEXT NULL,
  -- ACH debit mandate (PLAN.md §7.1 step 3)
  mandate_accepted_at       TIMESTAMPTZ NULL,      -- NULL = not authorized; `cli fund` refuses
  mandate_text              TEXT NULL,
  mandate_context           JSONB NULL,
  stripe_mandate_id         TEXT NULL,
  created_at                TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE funding_transfers (
  id                        UUID PRIMARY KEY,
  user_id                   UUID NOT NULL REFERENCES users(id),
  idempotency_key           TEXT NOT NULL UNIQUE,  -- sent to Stripe as the Idempotency-Key header
  stripe_payment_intent_id  TEXT NULL UNIQUE,      -- NULL until Stripe has answered
  amount_minor              BIGINT NOT NULL CHECK (amount_minor > 0),
  status                    TEXT NOT NULL
    CHECK (status IN ('initiating','processing','succeeded','failed')),
  created_at                TIMESTAMPTZ NOT NULL DEFAULT now(),
  updated_at                TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE authorizations (
  stripe_authorization_id  TEXT PRIMARY KEY,       -- also settles the final-status race (§6)
  agent_id                 UUID NULL REFERENCES agents(id),  -- NULL only on a placeholder row
  amount_minor             BIGINT NOT NULL CHECK (amount_minor >= 0),
  merchant_name            TEXT NULL,
  merchant_category        TEXT NULL,
  decision                 TEXT NOT NULL CHECK (decision IN ('approved','declined')),
  status                   TEXT NOT NULL CHECK (status IN ('pending','closed','reversed')),
  created_at               TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE policy_audit_log (
  id               BIGSERIAL PRIMARY KEY,
  ts               TIMESTAMPTZ NOT NULL DEFAULT now(),
  agent_id         UUID NULL,
  request          JSONB NOT NULL,
  decision         TEXT NOT NULL,
  rules_evaluated  JSONB NOT NULL,
  reason           TEXT NOT NULL
);
CREATE TRIGGER no_update_policy_audit_log BEFORE UPDATE OR DELETE ON policy_audit_log
  FOR EACH ROW EXECUTE FUNCTION forbid_mutation();

-- ADR-002: above-threshold purchases become requests a human approves (PLAN.md §8 "Approvals").
-- An approved row is the single-use, expiring grant.
CREATE TABLE approval_requests (
  id                        UUID PRIMARY KEY,
  agent_id                  UUID NOT NULL REFERENCES agents(id),
  merchant_name             TEXT NOT NULL,         -- catalog name
  amount_minor              BIGINT NOT NULL CHECK (amount_minor > 0),
  agent_reason              TEXT NULL,             -- shown to the approver as untrusted text only
  status                    TEXT NOT NULL DEFAULT 'requested'
    CHECK (status IN ('requested','approved','denied','used')),
  requested_at              TIMESTAMPTZ NOT NULL DEFAULT now(),
  request_expires_at        TIMESTAMPTZ NOT NULL,
  decided_at                TIMESTAMPTZ NULL,
  grant_expires_at          TIMESTAMPTZ NULL,
  used_at                   TIMESTAMPTZ NULL,
  used_by_authorization_id  TEXT NULL UNIQUE,
  CHECK (status <> 'approved' OR grant_expires_at IS NOT NULL),
  CHECK (status <> 'used' OR (used_at IS NOT NULL AND used_by_authorization_id IS NOT NULL))
);
CREATE INDEX approval_requests_lookup_idx
  ON approval_requests (agent_id, merchant_name, status);
"""


def run_raw_sql(sql: str) -> None:
    """Send SQL straight to psycopg, inside Alembic's transaction.

    op.execute() would parse `:name` as a bind parameter (e.g. in 'user:<uuid>:wallet_available')
    and `%` would need escaping; plain DDL with no parameters avoids both.
    """
    op.get_bind().connection.driver_connection.execute(sql)  # type: ignore[union-attr]


def upgrade() -> None:
    run_raw_sql(LEDGER)
    run_raw_sql(SUPPORTING)


def downgrade() -> None:
    run_raw_sql(
        """
        DROP TABLE IF EXISTS approval_requests, policy_audit_log, authorizations,
                             funding_transfers, bank_links, agents, users,
                             postings, journal_entries, accounts;
        DROP FUNCTION IF EXISTS forbid_mutation();
        DROP FUNCTION IF EXISTS check_entry_balanced();
        """
    )
