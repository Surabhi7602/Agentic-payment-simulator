# ADR-001: When do ACH funds become spendable?

- **Status:** Accepted
- **Date:** 2026-12-15
- **Decided by:** project owner
- **Draft note:** drafted by Claude from the owner's decision; owner to review and edit.

## Context

Users fund their wallet from a bank account through an ACH Direct Debit (Stripe), after
Plaid verifies the account. ACH is slow and not final when it starts:

- A PaymentIntent moves to `processing` when the debit is submitted, and to `succeeded` or
  `payment_failed` days later.
- A debit can fail **after** it was initiated, for example because the account has
  insufficient funds or the account holder disputes the authorization.

Meanwhile the agent spends through a card, and card spending is final from our side: once
we approve an authorization and the merchant captures it, the money has left the platform's
Issuing balance whatever happens to the ACH debit that funded it.

So the question is when money from a funding transfer may count towards what the agent can
spend.

## Options

1. **Spendable at `processing`.** Credit `wallet_available` as soon as the debit is
   submitted.
   - Fast: the agent can spend immediately.
   - If the debit later fails, money the agent already spent was never received. The wallet
     goes negative and the platform absorbs the loss. This is the classic ACH-return risk.
2. **Spendable at `succeeded`.** Hold the money in `wallet_pending` until Stripe reports
   the payment succeeded, then move it to `wallet_available`.
   - Safe: the agent can only spend money that has actually arrived.
   - Slow: with real ACH, new funds are unusable for several business days.
3. **Partial.** Make the first $X (or Y%) available at `processing`, the rest at
   `succeeded`.
   - Better experience with bounded risk.
   - Needs a limit, a way to recover the shortfall when a debit fails, and more ledger
     recipes and tests.

## Decision

**Option 2: funds become spendable only after the ACH payment succeeds.** While a transfer is
pending, spending of that money is blocked.

In the ledger (PLAN.md §6):

| Event | Effect |
|---|---|
| `processing` | money recorded in `wallet_pending` (not spendable) |
| `succeeded` | money moves from `wallet_pending` to `wallet_available` |
| `payment_failed` | money removed from `wallet_pending`; it never reached `wallet_available` |

The policy engine's balance rule reads `wallet_available` only, so pending money can never
approve a purchase.

## Consequences

**Positive**
- A failed ACH debit can never cause a loss: nothing was spendable until the money arrived.
- Simple ledger recipes and invariants; no shortfall recovery logic.
- The failure path in the demo is clean: the failed transfer disappears from
  `wallet_pending` and the agent's spendable balance never changed.

**Negative**
- With real ACH, new funds take several business days to become spendable. In the sandbox
  this is instant, so the demo doesn't show the delay; the README should explain it.
- A user who funds the wallet and immediately asks the agent to buy something will see a
  decline for insufficient balance. The CLI should show the pending amount so this is
  understandable.

**Not covered**
- ACH debits can still be reversed *after* `succeeded` (late returns and disputes). Disputes
  are a non-goal for this project (PLAN.md §1); the README should name this as a known gap.

**Revisit if** a faster funding experience becomes a goal: option 3 (partial availability with
a limit) is the natural next step.
