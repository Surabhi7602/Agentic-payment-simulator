"""ACH funding events -> ledger (PLAN.md §7.1 step 5, §7 webhook rules, §6 recipes).

Handles `payment_intent.processing`, `payment_intent.succeeded` and
`payment_intent.payment_failed` for PaymentIntents created by `cli fund`.

How an event is applied
- **The ledger decides what is posted; the status only moves forward.** For an event that
  doesn't move backwards, the handler posts *every* entry up to that step, e.g. `succeeded`
  posts the `processing` entry and then the `succeeded` entry. Entries already posted are
  no-ops, because their idempotency keys are business-derived (`stripe:<pi>:<step>`). So:
  - a repeated event posts nothing (duplicate delivery);
  - a skipped-ahead event (`succeeded` before `processing`) catches up;
  - a `processing` event still posts when `cli fund` has already set the status to
    `processing` (it does, in §7.1 step 4, without a ledger entry).
- **Stale** (would move the status backwards, e.g. `processing` after `succeeded`): ignored.
- **Duplicate** final status: ignored. **Conflict** (the *other* final status, e.g. `failed`
  after `succeeded`): ignored and logged as an error for reconciliation; never applied.
- **Not ours** (no matching transfer, e.g. from `stripe trigger`): ignored.
- **Mismatch** (amount, currency or PaymentIntent id differs from our record): nothing is
  posted, logged as an error. Posting a wrong amount would be worse than posting nothing.

Ignored events return normally (HTTP 200): Stripe resending them would never help.

Order of work (ADR-003, CLAUDE.md "no external API calls inside a DB transaction"):
1. find the transfer (short read);
2. if needed, fetch the fee from Stripe, *before* any transaction opens;
3. in one `wallet_transaction()` for the transfer's user: lock the transfer row, re-check,
   post the entries, then move the status with a conditional update. Any failure rolls
   everything back and the endpoint returns 500, so Stripe redelivers.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import stripe
from sqlalchemy import Connection, Engine, text

from agent_wallet.db import WEBHOOK_LOCK_TIMEOUT_MS, get_engine, wallet_transaction
from agent_wallet.ledger import recipes

logger = logging.getLogger(__name__)

CURRENCY = "usd"


class FundingStatus(StrEnum):
    INITIATING = "initiating"
    PROCESSING = "processing"
    SUCCEEDED = "succeeded"
    FAILED = "failed"


_RANK = {
    FundingStatus.INITIATING: 0,
    FundingStatus.PROCESSING: 1,
    FundingStatus.SUCCEEDED: 2,
    FundingStatus.FAILED: 2,
}
_FINAL = {FundingStatus.SUCCEEDED, FundingStatus.FAILED}

EVENT_TARGETS: dict[str, FundingStatus] = {
    "payment_intent.processing": FundingStatus.PROCESSING,
    "payment_intent.succeeded": FundingStatus.SUCCEEDED,
    "payment_intent.payment_failed": FundingStatus.FAILED,
}
FUNDING_EVENT_TYPES = tuple(EVENT_TARGETS)


class Outcome(StrEnum):
    APPLIED = "applied"
    DUPLICATE = "duplicate"
    STALE = "stale"
    CONFLICT = "conflict"
    MISMATCH = "mismatch"
    NOT_OURS = "not_ours"


class MalformedEvent(ValueError):
    """A signed event without the fields a PaymentIntent event must have."""


class FeeUnavailable(RuntimeError):
    """Stripe has no settled balance transaction for the payment yet; Stripe will retry."""


class StatusRaceError(RuntimeError):
    """The conditional status update matched no row. Rolls back; Stripe will retry."""


FeeLookup = Callable[[str], int]  # PaymentIntent id -> fee in minor units


@dataclass(frozen=True)
class PaymentIntentEvent:
    event_id: str
    target: FundingStatus
    payment_intent_id: str
    amount_minor: int
    currency: str
    funding_transfer_id: uuid.UUID | None  # from metadata.funding_transfer_id, set by cli fund


@dataclass(frozen=True)
class FundingTransfer:
    id: uuid.UUID
    user_id: uuid.UUID
    stripe_payment_intent_id: str | None
    amount_minor: int
    status: FundingStatus


def parse_event(event: Mapping[str, Any]) -> PaymentIntentEvent:
    target = EVENT_TARGETS.get(event.get("type", ""))
    data = event.get("data")
    obj = data.get("object") if isinstance(data, dict) else None
    if target is None or not isinstance(obj, dict) or obj.get("object") != "payment_intent":
        raise MalformedEvent("not a PaymentIntent funding event")
    pi_id, amount, currency = obj.get("id"), obj.get("amount"), obj.get("currency")
    if (
        not isinstance(pi_id, str)
        or isinstance(amount, bool)
        or not isinstance(amount, int)
        or not isinstance(currency, str)
    ):
        raise MalformedEvent("PaymentIntent is missing id, amount or currency")

    metadata = obj.get("metadata")
    raw_id = metadata.get("funding_transfer_id") if isinstance(metadata, dict) else None
    try:
        transfer_id = uuid.UUID(raw_id) if isinstance(raw_id, str) else None
    except ValueError:
        transfer_id = None

    return PaymentIntentEvent(
        event_id=str(event["id"]),
        target=target,
        payment_intent_id=pi_id,
        amount_minor=amount,
        currency=currency,
        funding_transfer_id=transfer_id,
    )


def classify(transfer: FundingTransfer, event: PaymentIntentEvent) -> Outcome:
    """What should happen to this transfer for this event. Pure; no I/O."""
    if transfer.stripe_payment_intent_id not in (None, event.payment_intent_id):
        return Outcome.MISMATCH
    if event.amount_minor != transfer.amount_minor or event.currency != CURRENCY:
        return Outcome.MISMATCH
    if _RANK[event.target] < _RANK[transfer.status]:
        return Outcome.STALE
    if transfer.status in _FINAL:
        return Outcome.DUPLICATE if event.target == transfer.status else Outcome.CONFLICT
    return Outcome.APPLIED


def entries_for(
    transfer: FundingTransfer, event: PaymentIntentEvent, fee: int
) -> list[recipes.EntrySpec]:
    """Every entry up to the event's step. Earlier ones already posted are no-ops on replay."""
    user, pi, amount = transfer.user_id, event.payment_intent_id, transfer.amount_minor
    specs = [recipes.ach_processing(user, pi, amount)]
    if event.target == FundingStatus.SUCCEEDED:
        specs.append(recipes.ach_succeeded(user, pi, amount, fee))
    elif event.target == FundingStatus.FAILED:
        specs.append(recipes.ach_failed(user, pi, amount))
    return specs


class FundingEventHandler:
    """The webhook handler for funding events. `fee_lookup` is called only for `succeeded`."""

    def __init__(
        self,
        *,
        fee_lookup: FeeLookup,
        engine: Engine | None = None,
        lock_timeout_ms: int = WEBHOOK_LOCK_TIMEOUT_MS,
    ) -> None:
        self._fee_lookup = fee_lookup
        self._engine = engine
        self._lock_timeout_ms = lock_timeout_ms

    def __call__(self, event: Mapping[str, Any]) -> None:
        self.handle(event)

    def handle(self, raw_event: Mapping[str, Any]) -> Outcome:
        event = parse_event(raw_event)
        engine = self._engine or get_engine()

        with engine.connect() as conn:
            transfer = _find_transfer(conn, event)
        if transfer is None:
            return self._log(event, Outcome.NOT_OURS)

        outcome = classify(transfer, event)
        if outcome is not Outcome.APPLIED:
            return self._log(event, outcome, transfer)

        # Status only moves forward, so a transfer that needs `succeeded` applied now can only
        # become "nothing to do" under the lock, never the reverse: fetching here is enough.
        fee = 0
        if event.target == FundingStatus.SUCCEEDED:
            fee = self._fee_lookup(event.payment_intent_id)

        with wallet_transaction(
            transfer.user_id, lock_timeout_ms=self._lock_timeout_ms, engine=engine
        ) as conn:
            transfer = _lock_transfer(conn, transfer.id)
            outcome = classify(transfer, event)
            if outcome is Outcome.APPLIED:
                for spec in entries_for(transfer, event, fee):
                    recipes.post(conn, spec)
                _advance_status(conn, transfer, event)
        return self._log(event, outcome, transfer)

    @staticmethod
    def _log(
        event: PaymentIntentEvent, outcome: Outcome, transfer: FundingTransfer | None = None
    ) -> Outcome:
        level = logging.ERROR if outcome in (Outcome.CONFLICT, Outcome.MISMATCH) else logging.INFO
        logger.log(
            level,
            "funding event %s (%s -> %s): %s; transfer %s was %s",
            event.event_id,
            event.payment_intent_id,
            event.target,
            outcome,
            transfer.id if transfer else "-",
            transfer.status if transfer else "-",
        )
        return outcome


_SELECT = (
    "SELECT id, user_id, stripe_payment_intent_id, amount_minor, status FROM funding_transfers"
)


def _row_to_transfer(row: Any) -> FundingTransfer:
    return FundingTransfer(
        id=row.id,
        user_id=row.user_id,
        stripe_payment_intent_id=row.stripe_payment_intent_id,
        amount_minor=row.amount_minor,
        status=FundingStatus(row.status),
    )


def _find_transfer(conn: Connection, event: PaymentIntentEvent) -> FundingTransfer | None:
    # By metadata first: the event can arrive before cli fund has stored the PaymentIntent id
    # (§7.1 step 4, "Webhook before step 4").
    if event.funding_transfer_id is not None:
        row = conn.execute(
            text(f"{_SELECT} WHERE id = :id"), {"id": event.funding_transfer_id}
        ).one_or_none()
    else:
        row = conn.execute(
            text(f"{_SELECT} WHERE stripe_payment_intent_id = :pi"),
            {"pi": event.payment_intent_id},
        ).one_or_none()
    return _row_to_transfer(row) if row is not None else None


def _lock_transfer(conn: Connection, transfer_id: uuid.UUID) -> FundingTransfer:
    row = conn.execute(text(f"{_SELECT} WHERE id = :id FOR UPDATE"), {"id": transfer_id}).one()
    return _row_to_transfer(row)


def _advance_status(conn: Connection, transfer: FundingTransfer, event: PaymentIntentEvent) -> None:
    """Conditional update (ADR-003): applies only if the status is still what we read."""
    result = conn.execute(
        text(
            "UPDATE funding_transfers"
            " SET status = :target,"
            "     stripe_payment_intent_id = COALESCE(stripe_payment_intent_id, :pi),"
            "     updated_at = now()"
            " WHERE id = :id AND status = :expected"
        ),
        {
            "target": event.target.value,
            "pi": event.payment_intent_id,
            "id": transfer.id,
            "expected": transfer.status.value,
        },
    )
    if result.rowcount != 1:
        raise StatusRaceError(f"funding transfer {transfer.id} changed status concurrently")


def stripe_fee_lookup(api_key: str) -> FeeLookup:
    """Read the ACH fee from the charge's balance transaction (PLAN.md §6 "Fees")."""
    client = stripe.StripeClient(api_key)

    def lookup(payment_intent_id: str) -> int:
        intent = client.v1.payment_intents.retrieve(
            payment_intent_id, params={"expand": ["latest_charge.balance_transaction"]}
        )
        charge = intent.latest_charge
        txn = charge.balance_transaction if isinstance(charge, stripe.Charge) else None
        if not isinstance(txn, stripe.BalanceTransaction):
            raise FeeUnavailable(f"no balance transaction yet for {payment_intent_id}")
        if txn.currency != CURRENCY:
            raise FeeUnavailable(f"unexpected settlement currency for {payment_intent_id}")
        return txn.fee

    return lookup
