# ADR-003: How are concurrent writes to a wallet made safe?

- **Status:** Accepted (revised 2026-12-15, replacing an earlier version of this decision)
- **Date:** 2026-12-15
- **Decided by:** project owner
- **Draft note:** drafted by Claude from the owner's decision; owner to review and edit.

## Context

Several transactions can change the same wallet at the same moment. Stripe sends each card
authorization, capture and ACH result as a separate webhook, and the server handles them in
parallel.

Example: the wallet has $100 available and two $70 purchases arrive together. Without
protection, both read $100, both pass the balance check, both post a hold, and the wallet ends
at −$40. Each decision was correct for what it saw; together they overspend.

The database doesn't prevent this on its own. The ledger is append-only, so the two
transactions insert different rows and never write the same row, and Postgres's default
isolation allows it. This is **write skew**.

It isn't only purchases. **Over-captures and force captures also reduce `wallet_available`**,
and they arrive as background webhooks. An authorization that reads the balance while a force
capture is landing can approve against money that is already gone.

Background events also race on single objects: a capture and an expiry for the same
authorization, or `succeeded` and `payment_failed` for the same ACH payment.

Constraint: the real-time authorization must answer Stripe within about two seconds.

## Options

1. **Per-user row lock (`SELECT ... FOR UPDATE`)** before reading the balance. Concurrent
   writers to the same wallet queue; each sees the previous one's postings. Predictable, no
   retry loop; waiting uses part of the time budget.
2. **SERIALIZABLE isolation with retry.** Postgres detects conflicting transactions and aborts
   one, which retries. No explicit locks, but needs retry loops, retries cost time, Postgres
   sometimes aborts transactions that didn't really conflict, and it only protects
   SERIALIZABLE transactions from *each other*.
3. **Stored balance row with a conditional update** (`UPDATE ... SET available = available - x
   WHERE available >= x`). Fast and atomic, but a second record of the balance that must stay
   in step with the ledger.
4. **Combine 1 and 2:** the lock for authorizations, SERIALIZABLE for background webhooks and
   CLI writes. *This was the first version of this decision; see "Revision" below.*

## Decision

**Option 1, applied everywhere: READ COMMITTED for every writing transaction, and one lock per
user taken by every transaction that posts to that user's wallet.** Races on a single object
are handled with conditional updates and unique keys. No SERIALIZABLE, no retry loops, no
stored balance. Full rules: PLAN.md §6 "Concurrency control".

1. **READ COMMITTED is required.** The pattern is "lock, then compute `SUM(postings)`". At
   READ COMMITTED each statement takes a fresh snapshot, so after waiting for the lock the
   `SUM` sees the previous holder's committed postings. At REPEATABLE READ the snapshot is
   fixed at the transaction's first statement, taken *before* the wait, so the `SUM` can show
   the old balance and approve an overdraft. Postgres raises no error, because the locked row
   itself was never modified. The lock helper checks the isolation level when it starts and
   refuses anything else, and a test fails if the level is ever raised.
2. **One lock per user.** `wallet_transaction(user_id, lock_timeout)` locks the user's
   `wallet_available` account row, which stands for all three of their wallet accounts. It is
   taken by authorizations, ACH results, captures of every kind, expiries and final-status
   reconciliation. `post_entry()` refuses to post to a user's wallet without that user's lock,
   so the rule is enforced by code.
3. **Timeouts fail safe.** For authorization, `lock_timeout` 500ms and `statement_timeout`
   1500ms, and a timeout means **decline**. For webhooks, 5s, and a timeout returns 500 so
   Stripe redelivers.
4. **No deadlocks.** No transaction touches two users' wallets, so each takes at most one lock.
5. **Single-object races** use conditional updates (`UPDATE ... WHERE id = :id AND status =
   :expected`, then require one row changed) and unique keys (ledger idempotency keys, the
   `authorizations` primary key, `used_by_authorization_id`).

## Why not SERIALIZABLE

The question to answer is which anomaly SERIALIZABLE would prevent that the design above
doesn't. Going through each race:

| Race | Handled by |
|---|---|
| Two purchases overspending one wallet | Per-user lock |
| A capture or force capture landing while a purchase reads the balance | Per-user lock |
| Duplicate Stripe events | Business-derived idempotency keys (UNIQUE) |
| `succeeded` vs `payment_failed` for one payment | Conditional update `WHERE status = 'processing'` |
| Capture vs expiry for one authorization | Conditional update `WHERE status = 'pending'` |
| One approval grant used twice | Conditional update `WHERE status = 'approved'` + UNIQUE |
| Stripe's "declined" event vs our open authorization | Per-user lock for ordering + `authorizations` primary key |

None is left for SERIALIZABLE to cover, so it would only add retry loops and a second model to
reason about.

## Revision

The first version of this decision (option 4) used the lock for authorizations and
SERIALIZABLE for background webhooks and CLI writes. A review found two problems:

- **It mixed isolation levels.** Postgres's SERIALIZABLE does not protect against anomalies
  involving a READ COMMITTED transaction, so SERIALIZABLE webhooks were never serialized against
  READ COMMITTED authorizations.
- **It wrongly assumed background handlers only increase `wallet_available`.** Over-captures
  and force captures decrease it, so an authorization could approve against a stale balance.

It also left unstated that the lock only works at READ COMMITTED. The revised decision fixes
all three.

## Consequences

**Positive**
- One mechanism, explainable in a sentence: lock the user's wallet, then read and write.
- No retry loops, no isolation-level gaps, no deadlocks.
- The ledger stays the only source of truth for balances.
- Every failure fails closed: a lock timeout declines a purchase, and a webhook timeout makes
  Stripe redeliver.
- Code enforces the rule: `post_entry()` refuses wallet postings without the lock, and a test
  catches any change to the isolation level.

**Negative**
- All writes for one user are processed one at a time, so background events can wait behind a
  purchase. With one agent per user this is negligible. A burst of purchases could hit the
  500ms lock timeout and be declined, which is the safe direction.
- Raising the isolation level, normally a "safer" change, breaks this design. The guard and the
  test exist for exactly this reason.

**Tests** (PLAN.md §10): the overdraft race; the isolation guard; the lock timeout;
`post_entry()` refusing unlocked wallet postings; force capture vs authorization; concurrent
capture/expiry and success/failure each applying once; and the final-status race in both
orders.

**Revisit if** wallets see enough concurrent purchases that lock waits cause declines. Option 3
(a stored balance with a conditional update) is the usual next step, at the cost of a second
source of truth.
