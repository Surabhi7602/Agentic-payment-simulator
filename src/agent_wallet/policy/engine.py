"""`evaluate()`: a pure function from (request, context, policy) to a Decision (PLAN.md §8).

No I/O, no clock, no randomness: the caller reads the facts (balance, spend today, grants,
the current time) under the user's wallet lock and passes them in. Every rule is evaluated
and recorded, even after one fails, so the audit log shows the full picture; the decision's
reason is the first failure.
"""

from __future__ import annotations

from agent_wallet.policy.model import (
    APPROVED,
    ApprovalGrant,
    Decision,
    Policy,
    PolicyContext,
    PurchaseRequest,
    Rule,
    RuleResult,
)


def evaluate(request: PurchaseRequest, ctx: PolicyContext, policy: Policy) -> Decision:
    amount = request.amount_minor
    grant = _usable_grant(request, ctx)

    results = (
        _check(
            Rule.CURRENCY,
            request.currency.lower() == policy.currency,
            f"{request.currency.lower()} vs policy {policy.currency}",
        ),
        _check(
            Rule.PER_TRANSACTION_CAP,
            amount <= policy.max_per_transaction_minor,
            f"{money(amount)} vs cap {money(policy.max_per_transaction_minor)}",
        ),
        _check(
            Rule.DAILY_CAP,
            ctx.spend_today_minor + amount <= policy.max_per_day_minor,
            f"{money(ctx.spend_today_minor)} spent today + {money(amount)}"
            f" vs cap {money(policy.max_per_day_minor)}",
        ),
        _merchant_rule(request, policy),
        _balance_rule(amount, ctx, policy),
        _approval_rule(amount, grant, policy),
    )

    approved = all(r.passed for r in results)
    reason = APPROVED if approved else next(r.rule.value for r in results if not r.passed)
    needs_grant = amount > policy.require_approval_above_minor
    return Decision(
        approved=approved,
        reason=reason,
        rules_evaluated=results,
        grant_id=grant.id if approved and needs_grant and grant is not None else None,
    )


def _check(rule: Rule, passed: bool, detail: str) -> RuleResult:
    return RuleResult(rule=rule, passed=passed, detail=detail)


def _merchant_rule(request: PurchaseRequest, policy: Policy) -> RuleResult:
    merchant = request.merchant
    if merchant.name in policy.blocked_merchants:
        return _check(Rule.MERCHANT, False, f"{merchant.name!r} is blocked")
    allowed = merchant.category in policy.allowed_merchant_categories
    return _check(
        Rule.MERCHANT,
        allowed,
        f"category {merchant.category!r} is {'allowed' if allowed else 'not allowed'}",
    )


def _balance_rule(amount: int, ctx: PolicyContext, policy: Policy) -> RuleResult:
    detail = f"{money(amount)} vs available {money(ctx.available_minor)}"
    if policy.allow_overdraft:
        return _check(Rule.BALANCE, True, f"{detail} (overdraft allowed)")
    return _check(Rule.BALANCE, amount <= ctx.available_minor, detail)


def _approval_rule(amount: int, grant: ApprovalGrant | None, policy: Policy) -> RuleResult:
    threshold = policy.require_approval_above_minor
    if amount <= threshold:
        return _check(Rule.APPROVAL, True, f"{money(amount)} is within {money(threshold)}")
    if grant is not None:
        return _check(
            Rule.APPROVAL, True, f"above {money(threshold)}; covered by approval {grant.id}"
        )
    return _check(Rule.APPROVAL, False, f"above {money(threshold)} and no usable approval")


def _usable_grant(request: PurchaseRequest, ctx: PolicyContext) -> ApprovalGrant | None:
    """ADR-002: approved, unexpired, same agent and merchant, purchase ≤ approved amount.
    If several qualify, use the one expiring first so the others stay available."""
    usable = [
        g
        for g in ctx.approved_grants
        if g.agent_id == request.agent_id
        and g.merchant_name == request.merchant.name
        and request.amount_minor <= g.amount_minor
        and ctx.now < g.grant_expires_at
    ]
    return min(usable, key=lambda g: (g.grant_expires_at, str(g.id)), default=None)


def money(minor: int) -> str:
    """Format cents for humans without floats: 12345 -> "$123.45", -500 -> "-$5.00"."""
    sign = "-" if minor < 0 else ""
    dollars, cents = divmod(abs(minor), 100)
    return f"{sign}${dollars:,}.{cents:02d}"
