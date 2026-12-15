# ADR-002: What happens above the approval threshold?

- **Status:** Accepted
- **Date:** 2026-12-15
- **Decided by:** project owner
- **Draft note:** drafted by Claude from the owner's decision; owner to review and edit.

## Context

The policy (`policy.yaml`) requires a human to approve purchases above a threshold
(`require_approval_above_minor`, $50 by default), below the per-purchase cap ($100).

Every purchase is decided in Stripe's real-time `issuing_authorization.request` webhook, which
must be answered within about two seconds. A human cannot be asked and answer within that
window, so approval cannot happen *during* the authorization.

The agent is untrusted (PLAN.md §1): it must not be able to approve its own purchases, and
nothing it writes should be able to talk the system into approving.

## Options

1. **Always decline above the threshold.** Simple, but the threshold becomes a hard cap and
   the approval setting means nothing.
2. **Pre-approved budget.** A human grants the agent extra headroom for a period
   ("up to $200 more today"). Flexible, but approves spending the human hasn't seen.
3. **Decline, request, approve, retry.** Decline with reason `needs_approval` and record an
   approval request; a human approves it via the CLI, creating a single-use, expiring grant;
   the agent retries the purchase, which the grant now permits.
4. **Hold the authorization open and approve later.** Not possible: the real-time webhook
   must answer within its deadline.

## Decision

**Option 3: decline with `needs_approval`, create an approval request; a human approves via
the CLI, creating a single-use, expiring grant; the agent retries.** Details in PLAN.md §8
"Approvals".

1. **Request.** A purchase that fails *only* the approval-threshold rule is declined with
   `needs_approval`, and an `approval_requests` row is created in the same transaction. An
   open request for the same agent, merchant and amount is reused rather than duplicated.
2. **Review.** `cli approvals list` shows open requests. The agent's stated reason is shown,
   clearly labelled as the agent's own unverified words.
3. **Decide.** `cli approvals approve <id>` or `cli approvals deny <id>`. Only a human at the
   CLI can do this; the agent has no tool for it.
4. **Retry.** The agent retries. An approved grant matches the same agent and merchant, for an
   amount up to the approved amount, before it expires. Using it marks it `used`, in the same
   transaction as the hold.
5. **Expiry.** An unanswered request lapses after 24 hours; an approved grant must be used
   within 1 hour (both set in `policy.yaml`).

Implementation choices made with the decision:
- **One table, `approval_requests`.** An approved request *is* the grant; status moves
  `requested → approved → used`, or `denied`.
- **Approval can't override other rules.** A purchase that also fails the daily cap,
  per-purchase cap, category list or balance creates no request, and a grant only lifts the
  threshold rule.
- **Single use is enforced by the database:** a grant is consumed with a conditional update
  (`... WHERE status = 'approved'`), so only one purchase can use it.
- **No restoring grants.** If the approved purchase is later reversed, the grant stays used and
  a human approves again if needed.

## Consequences

**Positive**
- Works within Stripe's real-time deadline: nothing waits on a human.
- A human sees and approves each specific purchase (merchant and amount), not a blank cheque.
- The agent cannot approve itself, and its text never affects a decision; at most it is shown
  to the approver, labelled as untrusted.
- Grants are narrow (one agent, one merchant, up to one amount, one use, short-lived), so a
  leaked or forgotten approval is worth little.

**Negative**
- Above-threshold purchases always take two attempts and a human in between; the agent must
  stop and report rather than finish the task.
- The merchant must match exactly, so a grant approved for one merchant can't be reused at a
  similar one.
- An approved purchase that is later reversed needs a second approval to try again.

**Risks to watch**
- The approver could be persuaded by the agent's reason text. Mitigated by labelling it, and by
  the approval being limited to the exact merchant and amount shown.

**Revisit if** approvals become frequent enough to be a burden; option 2 (a short, capped
budget) could then complement per-purchase grants.
