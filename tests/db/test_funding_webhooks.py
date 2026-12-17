"""Funding webhook handlers against real Postgres (PLAN.md §7 webhook rules, §10).

Stripe is not called: the fee lookup is a fake. One test goes through the HTTP endpoint with
signed payloads to check the Phase 1 "done when": replaying a webhook 10x yields one entry.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, text

from agent_wallet.api import create_app
from agent_wallet.config import Settings
from agent_wallet.db import WalletLockTimeout, wallet_transaction
from agent_wallet.ledger.accounts import (
    PlatformAccount,
    balance,
    create_user_wallet,
    ensure_platform_accounts,
    wallet_balances,
)
from agent_wallet.webhooks.funding import (
    FUNDING_EVENT_TYPES,
    FeeUnavailable,
    FundingEventHandler,
    Outcome,
)
from agent_wallet.webhooks.stripe_events import WEBHOOK_PATH

pytestmark = pytest.mark.db

AMOUNT = 50_000  # $500.00
FEE = 400  # $4.00

PROCESSING = "payment_intent.processing"
SUCCEEDED = "payment_intent.succeeded"
FAILED = "payment_intent.payment_failed"


class FakeFees:
    def __init__(self, fee: int = FEE, error: Exception | None = None) -> None:
        self.fee, self.error, self.calls = fee, error, []  # type: list[str]

    def __call__(self, payment_intent_id: str) -> int:
        self.calls.append(payment_intent_id)
        if self.error is not None:
            raise self.error
        return self.fee


# --- setup helpers --------------------------------------------------------------------------


@pytest.fixture
def engine(clean_db: Engine) -> Iterator[Engine]:
    with clean_db.begin() as conn:
        ensure_platform_accounts(conn)
    yield clean_db


def make_user(engine: Engine) -> uuid.UUID:
    user_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, name) VALUES (:id, 'Priya')"), {"id": user_id})
        create_user_wallet(conn, user_id)
    return user_id


def make_transfer(
    engine: Engine,
    user_id: uuid.UUID,
    *,
    status: str = "processing",
    pi: str | None = None,
    amount: int = AMOUNT,
) -> tuple[uuid.UUID, str]:
    """A funding_transfers row as `cli fund` leaves it. Returns (transfer id, PaymentIntent id)."""
    transfer_id = uuid.uuid4()
    pi_id = pi or f"pi_{uuid.uuid4().hex[:12]}"
    stored_pi = None if status == "initiating" else pi_id
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO funding_transfers"
                " (id, user_id, idempotency_key, stripe_payment_intent_id, amount_minor, status)"
                " VALUES (:id, :user, :key, :pi, :amount, :status)"
            ),
            {
                "id": transfer_id,
                "user": user_id,
                "key": f"fund:{transfer_id}",
                "pi": stored_pi,
                "amount": amount,
                "status": status,
            },
        )
    return transfer_id, pi_id


def pi_event(
    event_type: str,
    pi_id: str,
    transfer_id: uuid.UUID | None,
    *,
    amount: int = AMOUNT,
    currency: str = "usd",
) -> dict[str, Any]:
    metadata = {"funding_transfer_id": str(transfer_id)} if transfer_id else {}
    return {
        "id": f"evt_{uuid.uuid4().hex[:12]}",  # Stripe may use a new event id for a resend
        "type": event_type,
        "data": {
            "object": {
                "object": "payment_intent",
                "id": pi_id,
                "amount": amount,
                "currency": currency,
                "metadata": metadata,
            }
        },
    }


def status_of(engine: Engine, transfer_id: uuid.UUID) -> tuple[str, str | None]:
    with engine.connect() as conn:
        row = conn.execute(
            text("SELECT status, stripe_payment_intent_id FROM funding_transfers WHERE id = :id"),
            {"id": transfer_id},
        ).one()
    return row.status, row.stripe_payment_intent_id


def entry_kinds(engine: Engine, pi_id: str) -> list[str]:
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT kind FROM journal_entries WHERE external_ref = :pi ORDER BY created_at"),
            {"pi": pi_id},
        ).scalars()
        return list(rows)


def wallet(engine: Engine, user_id: uuid.UUID) -> tuple[int, int, int]:
    with engine.connect() as conn:
        b = wallet_balances(conn, user_id)
    return b.pending_minor, b.available_minor, b.held_minor


def platform(engine: Engine, account: PlatformAccount) -> int:
    with engine.connect() as conn:
        return balance(conn, account)


@pytest.fixture
def fees() -> FakeFees:
    return FakeFees()


@pytest.fixture
def handler(engine: Engine, fees: FakeFees) -> FundingEventHandler:
    return FundingEventHandler(fee_lookup=fees, engine=engine)


# --- the normal path ------------------------------------------------------------------------


def test_processing_then_succeeded(engine: Engine, handler: FundingEventHandler) -> None:
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user)

    assert handler.handle(pi_event(PROCESSING, pi, transfer)) is Outcome.APPLIED
    assert wallet(engine, user) == (AMOUNT, 0, 0)  # owed to the user, not spendable (ADR-001)
    assert status_of(engine, transfer) == ("processing", pi)

    assert handler.handle(pi_event(SUCCEEDED, pi, transfer)) is Outcome.APPLIED
    assert wallet(engine, user) == (0, AMOUNT, 0)
    assert status_of(engine, transfer) == ("succeeded", pi)
    assert entry_kinds(engine, pi) == ["ach_processing", "ach_succeeded"]
    # The platform absorbs the fee; the user is credited the full amount.
    assert platform(engine, PlatformAccount.STRIPE_BALANCE) == AMOUNT - FEE
    assert platform(engine, PlatformAccount.STRIPE_FEES) == FEE
    assert platform(engine, PlatformAccount.ACH_IN_TRANSIT) == 0


def test_processing_posts_even_though_cli_fund_already_set_processing(
    engine: Engine, handler: FundingEventHandler
) -> None:
    """Regression: `cli fund` moves the row to `processing` without a ledger entry (§7.1 step
    4). A rule of "status already reached = stale" would drop the pending entry."""
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user, status="processing")
    assert handler.handle(pi_event(PROCESSING, pi, transfer)) is Outcome.APPLIED
    assert wallet(engine, user) == (AMOUNT, 0, 0)


def test_failed_after_processing_removes_pending(
    engine: Engine, handler: FundingEventHandler, fees: FakeFees
) -> None:
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user)
    handler.handle(pi_event(PROCESSING, pi, transfer))

    assert handler.handle(pi_event(FAILED, pi, transfer)) is Outcome.APPLIED
    assert wallet(engine, user) == (0, 0, 0)
    assert status_of(engine, transfer)[0] == "failed"
    assert platform(engine, PlatformAccount.ACH_IN_TRANSIT) == 0
    assert fees.calls == []  # only `succeeded` needs the fee


# --- duplicates (the Phase 1 "done when") ---------------------------------------------------


@pytest.mark.parametrize("event_type", [PROCESSING, SUCCEEDED, FAILED])
def test_each_event_replayed_10x_posts_once(
    engine: Engine, handler: FundingEventHandler, event_type: str
) -> None:
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user)
    outcomes = [handler.handle(pi_event(event_type, pi, transfer)) for _ in range(10)]

    assert outcomes[0] is Outcome.APPLIED
    expected_repeat = Outcome.APPLIED if event_type == PROCESSING else Outcome.DUPLICATE
    assert set(outcomes[1:]) == {expected_repeat}  # `processing` re-applies as a no-op
    expected = {
        PROCESSING: ["ach_processing"],
        SUCCEEDED: ["ach_processing", "ach_succeeded"],
        FAILED: ["ach_processing", "ach_failed"],
    }[event_type]
    assert entry_kinds(engine, pi) == expected


def test_http_replay_10x_yields_one_entry(engine: Engine, fees: FakeFees) -> None:
    """End to end through the endpoint: signature check, dispatch, handler, ledger."""
    secret = "whsec_db_test"
    funding = FundingEventHandler(fee_lookup=fees, engine=engine)
    settings = Settings(_env_file=None, stripe_webhook_secret=secret)  # type: ignore[call-arg]
    client = TestClient(
        create_app(
            settings=settings, stripe_event_handlers=dict.fromkeys(FUNDING_EVENT_TYPES, funding)
        )
    )
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user)
    body = json.dumps(pi_event(SUCCEEDED, pi, transfer)).encode()

    for _ in range(10):
        t = int(time.time())
        digest = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
        response = client.post(
            WEBHOOK_PATH, content=body, headers={"Stripe-Signature": f"t={t},v1={digest}"}
        )
        assert response.status_code == 200

    assert entry_kinds(engine, pi) == ["ach_processing", "ach_succeeded"]
    assert wallet(engine, user) == (0, AMOUNT, 0)
    assert len(fees.calls) == 1  # Stripe is asked for the fee once, not on every replay


# --- out of order ---------------------------------------------------------------------------


def test_skipped_ahead_succeeded_catches_up(engine: Engine, handler: FundingEventHandler) -> None:
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user)

    assert handler.handle(pi_event(SUCCEEDED, pi, transfer)) is Outcome.APPLIED
    assert entry_kinds(engine, pi) == ["ach_processing", "ach_succeeded"]
    assert wallet(engine, user) == (0, AMOUNT, 0)

    # The late `processing` event is stale: ignored, nothing posted.
    assert handler.handle(pi_event(PROCESSING, pi, transfer)) is Outcome.STALE
    assert entry_kinds(engine, pi) == ["ach_processing", "ach_succeeded"]
    assert status_of(engine, transfer)[0] == "succeeded"


def test_failed_while_initiating_catches_up_to_net_zero(
    engine: Engine, handler: FundingEventHandler
) -> None:
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user, status="initiating")
    assert handler.handle(pi_event(FAILED, pi, transfer)) is Outcome.APPLIED
    assert entry_kinds(engine, pi) == ["ach_processing", "ach_failed"]
    assert wallet(engine, user) == (0, 0, 0)
    assert status_of(engine, transfer) == ("failed", pi)


def test_opposite_final_status_is_a_conflict_and_ignored(
    engine: Engine, handler: FundingEventHandler
) -> None:
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user)
    handler.handle(pi_event(SUCCEEDED, pi, transfer))

    assert handler.handle(pi_event(FAILED, pi, transfer)) is Outcome.CONFLICT
    assert wallet(engine, user) == (0, AMOUNT, 0)
    assert status_of(engine, transfer)[0] == "succeeded"
    assert entry_kinds(engine, pi) == ["ach_processing", "ach_succeeded"]


def test_concurrent_succeeded_and_failed_apply_exactly_one(engine: Engine, fees: FakeFees) -> None:
    """PLAN.md §10 "Conditional updates": deliver both at once; exactly one wins."""
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user)
    handler = FundingEventHandler(fee_lookup=fees, engine=engine)
    barrier = threading.Barrier(2)
    outcomes: dict[str, Outcome] = {}

    def deliver(event_type: str) -> None:
        barrier.wait()
        outcomes[event_type] = handler.handle(pi_event(event_type, pi, transfer))

    threads = [threading.Thread(target=deliver, args=(t,)) for t in (SUCCEEDED, FAILED)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(outcomes.values()) == sorted([Outcome.APPLIED, Outcome.CONFLICT])
    winner = SUCCEEDED if outcomes[SUCCEEDED] is Outcome.APPLIED else FAILED
    final, _ = status_of(engine, transfer)
    assert final == ("succeeded" if winner == SUCCEEDED else "failed")
    assert wallet(engine, user) == ((0, AMOUNT, 0) if winner == SUCCEEDED else (0, 0, 0))
    assert len(entry_kinds(engine, pi)) == 2


# --- finding the transfer -------------------------------------------------------------------


def test_event_before_cli_fund_stored_the_payment_intent_id(
    engine: Engine, handler: FundingEventHandler
) -> None:
    """§7.1 step 4: found by metadata.funding_transfer_id; the PI id is filled in."""
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user, status="initiating")
    assert status_of(engine, transfer) == ("initiating", None)

    assert handler.handle(pi_event(PROCESSING, pi, transfer)) is Outcome.APPLIED
    assert status_of(engine, transfer) == ("processing", pi)


def test_unknown_payment_intent_is_ignored(
    engine: Engine, handler: FundingEventHandler, fees: FakeFees
) -> None:
    """E.g. `stripe trigger`: a PaymentIntent we never created."""
    assert handler.handle(pi_event(SUCCEEDED, "pi_not_ours", None)) is Outcome.NOT_OURS
    assert handler.handle(pi_event(SUCCEEDED, "pi_x", uuid.uuid4())) is Outcome.NOT_OURS
    assert entry_kinds(engine, "pi_not_ours") == []
    assert fees.calls == []


@pytest.mark.parametrize(
    "change",
    [
        {"amount": AMOUNT + 1},
        {"currency": "eur"},
        {"pi": "pi_someone_else"},
    ],
)
def test_mismatch_posts_nothing(
    engine: Engine, handler: FundingEventHandler, fees: FakeFees, change: dict[str, Any]
) -> None:
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user)
    event = pi_event(
        SUCCEEDED,
        change.get("pi", pi),
        transfer,
        amount=change.get("amount", AMOUNT),
        currency=change.get("currency", "usd"),
    )
    assert handler.handle(event) is Outcome.MISMATCH
    assert entry_kinds(engine, pi) == entry_kinds(engine, change.get("pi", pi)) == []
    assert status_of(engine, transfer)[0] == "processing"
    assert fees.calls == []


# --- failures roll back and let Stripe retry ------------------------------------------------


def test_fee_lookup_failure_changes_nothing(engine: Engine) -> None:
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user)
    failing = FundingEventHandler(fee_lookup=FakeFees(error=FeeUnavailable("x")), engine=engine)
    with pytest.raises(FeeUnavailable):
        failing.handle(pi_event(SUCCEEDED, pi, transfer))
    assert entry_kinds(engine, pi) == []
    assert status_of(engine, transfer)[0] == "processing"

    # Stripe's retry then succeeds.
    ok = FundingEventHandler(fee_lookup=FakeFees(), engine=engine)
    assert ok.handle(pi_event(SUCCEEDED, pi, transfer)) is Outcome.APPLIED


def test_lock_timeout_changes_nothing(engine: Engine, fees: FakeFees) -> None:
    user = make_user(engine)
    transfer, pi = make_transfer(engine, user)
    impatient = FundingEventHandler(fee_lookup=fees, engine=engine, lock_timeout_ms=100)

    # Someone else holds the user's wallet lock for the whole attempt.
    with (
        wallet_transaction(user, lock_timeout_ms=1000, engine=engine),
        pytest.raises(WalletLockTimeout),
    ):
        impatient.handle(pi_event(PROCESSING, pi, transfer))

    assert entry_kinds(engine, pi) == []
    assert status_of(engine, transfer)[0] == "processing"
    assert impatient.handle(pi_event(PROCESSING, pi, transfer)) is Outcome.APPLIED
