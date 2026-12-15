# Agentic Payment Simulator

Gives an AI agent its own payment card, with spending rules it can't get around. Runs entirely
on the **Stripe and Plaid sandboxes**: no real money moves.

> **Status:** early build. The database, ledger and wallet lock work and are tested; funding,
> the card, the agent and reconciliation are planned.

## How it works

1. **Funding.** The user links a bank (Plaid) and moves money in by ACH (Stripe). ACH is slow
   and can fail, so money stays **pending** until it actually arrives.
2. **Spending.** The agent has a virtual card (Stripe Issuing). For each purchase, Stripe asks
   our server to approve or decline within about two seconds.
3. **Rules.** A deterministic policy engine decides, outside the AI: caps, allowed shop
   categories, balance, and human approval for larger purchases.
4. **Records.** Every movement goes into a double-entry ledger, checked against Stripe's records.

## Key ideas

- **The agent is untrusted.** It can only *ask* to buy. It can't approve itself, and its
  explanations never affect a decision.
- **Double-entry ledger.** Every entry moves money between accounts and must sum to zero. The
  database rejects unbalanced entries and any edit or deletion. Amounts are whole cents.
- **Pending, available, held.** Only *available* money can be spent; *held* is reserved for
  approved purchases not yet finalised.
- **No double-spending.** Each change to a wallet takes that user's lock first. In tests, five
  simultaneous $70 purchases against $100 approve exactly one; without the lock the wallet
  ends at −$250.
- **Safe retries.** Duplicate or out-of-order Stripe events change nothing.
- **Fail closed.** Errors or timeouts while deciding a purchase mean *decline*.

Design decisions: [ADR-001](docs/adr/001-when-ach-funds-become-spendable.md) (when funds are
spendable), [ADR-002](docs/adr/002-approval-flow-above-threshold.md) (human approval),
[ADR-003](docs/adr/003-concurrency-for-holds.md) (concurrency). Full design: [PLAN.md](PLAN.md).

## Running it

Needs [uv](https://docs.astral.sh/uv/) and Docker Desktop.

```bash
make install && make up && make migrate
make check                  # lint, type check, tests
uv run agent-wallet doctor  # check config and database
```

The app refuses to start with anything but a Stripe test key (`sk_test_`) and the Plaid sandbox.

## Roadmap

1. Setup, schema, ledger, wallet lock: **in progress**
2. Funding: Plaid, ACH, policy engine
3. Spending: card, real-time approval, AI agent
4. Reconciliation and end-to-end demo
