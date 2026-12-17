"""Types for the policy engine (PLAN.md §8).

`PurchaseRequest` deliberately has **no field for the agent's stated reason**: the engine can't
use it in a decision even by mistake (CLAUDE.md "the agent is untrusted"). The reason is
written to the audit log separately. The merchant's category comes from the catalog or from
Stripe's `merchant_data`, never from the agent.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


def _positive_int(name: str, value: int) -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer number of cents, got {value!r}")


def _aware(name: str, value: datetime) -> None:
    if value.tzinfo is None:
        raise ValueError(f"{name} must be timezone-aware")


class Policy(BaseModel):
    """Limits for an agent, loaded from `policy.yaml` (`agent_defaults`)."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    currency: str
    max_per_transaction_minor: int = Field(gt=0)
    max_per_day_minor: int = Field(gt=0)
    require_approval_above_minor: int = Field(ge=0)
    approval_request_ttl_minutes: int = Field(gt=0)
    approval_grant_ttl_minutes: int = Field(gt=0)
    allowed_merchant_categories: frozenset[str]
    blocked_merchants: frozenset[str] = frozenset()
    allow_overdraft: bool = False

    @field_validator("currency")
    @classmethod
    def _lowercase_currency(cls, value: str) -> str:
        # Stripe uses lowercase ISO codes ("usd"); the YAML may say "USD".
        if len(value) != 3 or not value.isalpha():
            raise ValueError(f"currency must be a 3-letter ISO code, got {value!r}")
        return value.lower()

    @field_validator("allowed_merchant_categories", "blocked_merchants", mode="before")
    @classmethod
    def _list_to_frozenset(cls, value: object) -> object:
        return frozenset(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def _limits_are_consistent(self) -> Policy:
        if self.max_per_transaction_minor > self.max_per_day_minor:
            raise ValueError("max_per_transaction_minor must not exceed max_per_day_minor")
        if self.require_approval_above_minor > self.max_per_transaction_minor:
            # Approval could never be needed: almost certainly a typo in the YAML.
            raise ValueError(
                "require_approval_above_minor must not exceed max_per_transaction_minor"
            )
        return self

    @property
    def approval_request_ttl(self) -> timedelta:
        return timedelta(minutes=self.approval_request_ttl_minutes)

    @property
    def approval_grant_ttl(self) -> timedelta:
        return timedelta(minutes=self.approval_grant_ttl_minutes)


@dataclass(frozen=True)
class Merchant:
    name: str  # the catalog name
    category: str  # Stripe merchant category, e.g. "book_stores"


@dataclass(frozen=True)
class PurchaseRequest:
    agent_id: uuid.UUID
    merchant: Merchant
    amount_minor: int
    currency: str

    def __post_init__(self) -> None:
        _positive_int("amount_minor", self.amount_minor)


@dataclass(frozen=True)
class ApprovalGrant:
    """An `approval_requests` row with status `approved` (ADR-002)."""

    id: uuid.UUID
    agent_id: uuid.UUID
    merchant_name: str
    amount_minor: int  # the approved amount: the purchase may be this much or less
    grant_expires_at: datetime

    def __post_init__(self) -> None:
        _positive_int("amount_minor", self.amount_minor)
        _aware("grant_expires_at", self.grant_expires_at)


@dataclass(frozen=True)
class PolicyContext:
    """Facts read from the database, under the user's wallet lock, before evaluating."""

    available_minor: int  # can be negative after an over-capture (PLAN.md §6)
    spend_today_minor: int
    approved_grants: tuple[ApprovalGrant, ...]  # approved, unused grants for this agent
    now: datetime

    def __post_init__(self) -> None:
        _aware("now", self.now)


class Rule(StrEnum):
    """The rules, in evaluation order. Each value is also its decline reason."""

    CURRENCY = "currency_mismatch"
    PER_TRANSACTION_CAP = "over_per_transaction_cap"
    DAILY_CAP = "over_daily_cap"
    MERCHANT = "merchant_not_allowed"
    BALANCE = "insufficient_funds"
    APPROVAL = "needs_approval"


@dataclass(frozen=True)
class RuleResult:
    rule: Rule
    passed: bool
    detail: str  # human-readable, for the audit log


APPROVED = "approved"


@dataclass(frozen=True)
class Decision:
    approved: bool
    reason: str  # "approved", or the first failed rule's decline reason
    rules_evaluated: tuple[RuleResult, ...]
    grant_id: uuid.UUID | None = None  # the grant to mark used, if one was needed

    @property
    def failed_rules(self) -> tuple[Rule, ...]:
        return tuple(r.rule for r in self.rules_evaluated if not r.passed)

    @property
    def should_request_approval(self) -> bool:
        """ADR-002: create an approval request only if rule 6 is the *sole* failure.
        Approval can't override the caps, the merchant list or the balance."""
        return self.failed_rules == (Rule.APPROVAL,)
