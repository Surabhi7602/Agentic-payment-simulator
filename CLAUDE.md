# CLAUDE.md

A card for an AI agent: Stripe Issuing + Stripe ACH + Plaid **sandboxes**, a double-entry
ledger in Postgres, and a deterministic policy engine. `PLAN.md` is the source of truth for
design and scope; read the relevant section before changing a component.

## Commands
- `make install` — Python 3.12 + deps via `uv`
- `make up` / `make down` / `make reset-db` — Postgres in Docker
- `make migrate` — apply migrations to the dev DB
- `make test` — migrates the `wallet_test` DB, then runs pytest
- `make check` — lint + typecheck + tests (run before saying work is done)
- Keep the project out of iCloud-synced folders (e.g. `~/Desktop`, `~/Documents` with
  "Desktop & Documents" sync on). iCloud re-marks the venv's `.pth` files hidden, Python 3.12
  skips hidden `.pth` files, and imports fail with `ModuleNotFoundError: agent_wallet`. It
  would also upload `.env`. The project lives in `~/code/Agentic-payment-simulator`.

## Rules that must not be broken
- **Sandbox only.** `config.py` refuses non-`sk_test_` Stripe keys and any `PLAID_ENV` other
  than `sandbox`. Never weaken these guards. Never commit `.env`.
- **Never log secrets**, Plaid access tokens, card numbers, or full webhook payloads.
- **Money is integer minor units** (`BIGINT` cents, `*_minor` names). Never floats.
- **Ledger:** only `ledger.service.post_entry()` writes `journal_entries`/`postings`. The ledger
  is append-only (DB triggers enforce it); corrections are new reversing entries. Every entry
  sums to zero. Idempotency keys come from the business event, not the Stripe event id.
- **Migrations:** never edit a migration once committed or shared; add a new numbered one.
- **No external API calls inside a DB transaction.** Fetch from Stripe first, then write.
- **Concurrency (ADR-003, PLAN.md §6):** every writing transaction runs at READ COMMITTED
  (never raise it: the lock pattern silently allows overdrafts at REPEATABLE READ). Every
  transaction that posts to a user's wallet accounts takes that user's lock via
  `wallet_transaction()`. Status changes are conditional updates (`WHERE status = :expected`,
  check the row count). No SERIALIZABLE, no retry loops.
- **The agent is untrusted.** Policy is enforced outside the model; the agent's `reason` and
  any merchant category it claims are never used in a decision.

## Decisions owned by the project owner
All three ADRs are decided by the owner (PLAN.md §13); do not change them without asking:
- ADR-001: ACH funds are spendable only after `succeeded`; pending funds can't be spent.
- ADR-002: above-threshold purchases are declined with `needs_approval`, a human approves via
  the CLI, creating a single-use, expiring grant; the agent retries. The agent never gets an
  approval tool.
- ADR-003: READ COMMITTED everywhere + one wallet lock per user for every wallet posting;
  conditional updates and unique keys for status changes.
