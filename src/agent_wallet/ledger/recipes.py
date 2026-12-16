"""Posting recipes: which accounts move for each money event (PLAN.md §6 recipes table).

Each function returns an `EntrySpec`: the idempotency key, entry kind, Stripe reference and
postings. Nothing is written here; pass the spec to `post(conn, spec)` (or `post_entry`).

Idempotency keys are derived from the *business* event, e.g. "PaymentIntent pi_123 succeeded",
never from Stripe's event id, so a redelivered or re-sent event maps to the same key and
posts nothing new.

Amounts are minor units (cents) and must be positive. Postings that would be zero (e.g. no
fee, or a capture equal to the hold) are left out, because the ledger rejects zero postings.

Sign convention: debit = +, credit = -. User wallet accounts are liabilities, so + takes
money out of a bucket and - puts money into it.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import Connection

from agent_wallet.ledger.accounts import (
    EntryKind,
    PlatformAccount,
    WalletAccount,
    user_account_code,
)
from agent_wallet.ledger.service import Posting, PostResult, post_entry


@dataclass(frozen=True)
class EntrySpec:
    idempotency_key: str
    kind: EntryKind
    external_ref: str
    postings: tuple[Posting, ...]


def post(conn: Connection, spec: EntrySpec) -> PostResult:
    return post_entry(
        conn,
        idempotency_key=spec.idempotency_key,
        kind=spec.kind,
        external_ref=spec.external_ref,
        postings=spec.postings,
    )


def _positive(name: str, value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive integer number of cents, got {value!r}")
    return value


def _nonzero(*postings: Posting) -> tuple[Posting, ...]:
    return tuple(p for p in postings if p.amount_minor != 0)


def _wallet(user_id: uuid.UUID, account: WalletAccount) -> str:
    return user_account_code(user_id, account)


# --- Funding (ACH) ---------------------------------------------------------------------------


def ach_processing(user_id: uuid.UUID, payment_intent_id: str, amount: int) -> EntrySpec:
    """ACH debit submitted: money is on its way, owed to the user but not spendable."""
    x = _positive("amount", amount)
    return EntrySpec(
        idempotency_key=f"stripe:{payment_intent_id}:processing",
        kind=EntryKind.ACH_PROCESSING,
        external_ref=payment_intent_id,
        postings=(
            Posting(PlatformAccount.ACH_IN_TRANSIT, x),
            Posting(_wallet(user_id, WalletAccount.PENDING), -x),
        ),
    )


def ach_succeeded(
    user_id: uuid.UUID, payment_intent_id: str, amount: int, fee: int = 0
) -> EntrySpec:
    """ACH settled: money arrives (minus Stripe's fee) and becomes spendable (ADR-001)."""
    x = _positive("amount", amount)
    if isinstance(fee, bool) or not isinstance(fee, int) or not 0 <= fee < x:
        raise ValueError(f"fee must be an integer with 0 <= fee < amount, got {fee!r}")
    return EntrySpec(
        idempotency_key=f"stripe:{payment_intent_id}:succeeded",
        kind=EntryKind.ACH_SUCCEEDED,
        external_ref=payment_intent_id,
        postings=_nonzero(
            Posting(PlatformAccount.STRIPE_BALANCE, x - fee),
            Posting(PlatformAccount.STRIPE_FEES, fee),
            Posting(PlatformAccount.ACH_IN_TRANSIT, -x),
            Posting(_wallet(user_id, WalletAccount.PENDING), x),
            Posting(_wallet(user_id, WalletAccount.AVAILABLE), -x),
        ),
    )


def ach_failed(user_id: uuid.UUID, payment_intent_id: str, amount: int) -> EntrySpec:
    """ACH failed after processing: the pending money never arrives."""
    x = _positive("amount", amount)
    return EntrySpec(
        idempotency_key=f"stripe:{payment_intent_id}:failed",
        kind=EntryKind.ACH_FAILED,
        external_ref=payment_intent_id,
        postings=(
            Posting(_wallet(user_id, WalletAccount.PENDING), x),
            Posting(PlatformAccount.ACH_IN_TRANSIT, -x),
        ),
    )


def issuing_funding(topup_id: str, amount: int) -> EntrySpec:
    """Move funds to the Issuing balance. Simulated in the sandbox (PLAN.md §6 note)."""
    x = _positive("amount", amount)
    return EntrySpec(
        idempotency_key=f"stripe:{topup_id}:issuing_funding",
        kind=EntryKind.ISSUING_FUNDING,
        external_ref=topup_id,
        postings=(
            Posting(PlatformAccount.ISSUING_BALANCE, x),
            Posting(PlatformAccount.STRIPE_BALANCE, -x),
        ),
    )


# --- Spending (Issuing) ----------------------------------------------------------------------


def auth_hold(user_id: uuid.UUID, authorization_id: str, amount: int) -> EntrySpec:
    """Purchase approved: reserve the amount (available -> held)."""
    a = _positive("amount", amount)
    return EntrySpec(
        idempotency_key=f"stripe:{authorization_id}:hold",
        kind=EntryKind.AUTH_HOLD,
        external_ref=authorization_id,
        postings=(
            Posting(_wallet(user_id, WalletAccount.AVAILABLE), a),
            Posting(_wallet(user_id, WalletAccount.HELD), -a),
        ),
    )


def capture(user_id: uuid.UUID, authorization_id: str, held: int, captured: int) -> EntrySpec:
    """Merchant finalises the charge. Covers all three cases in one entry:

    - captured == held: the hold becomes the payment;
    - captured <  held: the unused part goes back to available;
    - captured >  held (e.g. a tip): the extra comes out of available. Captures can't be
      declined, so this can take available below zero (PLAN.md §6).
    """
    a = _positive("held", held)
    c = _positive("captured", captured)
    return EntrySpec(
        idempotency_key=f"stripe:{authorization_id}:capture",
        kind=EntryKind.CAPTURE,
        external_ref=authorization_id,
        postings=_nonzero(
            Posting(_wallet(user_id, WalletAccount.HELD), a),
            Posting(_wallet(user_id, WalletAccount.AVAILABLE), c - a),
            Posting(PlatformAccount.ISSUING_BALANCE, -c),
        ),
    )


def force_capture(user_id: uuid.UUID, transaction_id: str, amount: int) -> EntrySpec:
    """A charge with no prior authorization. Recorded regardless; can take available below 0."""
    c = _positive("amount", amount)
    return EntrySpec(
        idempotency_key=f"stripe:{transaction_id}:force_capture",
        kind=EntryKind.FORCE_CAPTURE,
        external_ref=transaction_id,
        postings=(
            Posting(_wallet(user_id, WalletAccount.AVAILABLE), c),
            Posting(PlatformAccount.ISSUING_BALANCE, -c),
        ),
    )


def auth_release(user_id: uuid.UUID, authorization_id: str, amount: int) -> EntrySpec:
    """Hold expired, reversed, or declined by Stripe after we held: held -> available."""
    a = _positive("amount", amount)
    return EntrySpec(
        idempotency_key=f"stripe:{authorization_id}:release",
        kind=EntryKind.AUTH_RELEASE,
        external_ref=authorization_id,
        postings=(
            Posting(_wallet(user_id, WalletAccount.HELD), a),
            Posting(_wallet(user_id, WalletAccount.AVAILABLE), -a),
        ),
    )
