"""Property tests: random sequences of money events against the real ledger (PLAN.md §10).

Hypothesis generates sequences of funding, failures, out-of-order settlement, Issuing
funding, purchases, captures (exact, partial, over), force captures, expiries and replays of
anything already posted, for two users. Each step is posted through the real recipes,
post_entry() and wallet lock, into the test Postgres.

A plain-Python model tracks what every balance *should* be. After every step we check:
1. every journal entry sums to 0, and all postings together sum to 0;
2. an authorization never takes `available` below 0; only over-captures and force captures may;
3. replaying any earlier event posts nothing and changes no balance;
4. every user and platform balance equals the model, so for each user
   pending + available + held == funded (not failed) - captured.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field

import pytest
from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.exc import OperationalError

from agent_wallet.db import wallet_transaction
from agent_wallet.ledger import recipes
from agent_wallet.ledger.accounts import (
    PlatformAccount,
    available_balance,
    balance,
    create_user_wallet,
    ensure_platform_accounts,
    wallet_balances,
)

pytestmark = pytest.mark.db

TEST_DATABASE_URL = os.environ.get(
    "TEST_DATABASE_URL", "postgresql+psycopg://wallet:wallet@localhost:5432/wallet_test"
)
APP_TABLES = (
    "approval_requests, policy_audit_log, authorizations, funding_transfers, bank_links, "
    "agents, users, postings, journal_entries, accounts"
)
LOCK_MS = 5000
AMOUNTS = st.integers(min_value=1, max_value=200_000)  # up to $2,000

_engine: Engine | None = None


def engine() -> Engine:
    global _engine
    if _engine is None:
        _engine = create_engine(TEST_DATABASE_URL)
        try:
            with _engine.connect() as conn:
                conn.execute(text("SELECT 1 FROM alembic_version"))
        except OperationalError:
            pytest.skip("test database not reachable: run `make up`, then `make test`")
    return _engine


@dataclass
class UserModel:
    pending: int = 0
    available: int = 0
    held: int = 0
    funded: int = 0  # ACH that reached processing and hasn't failed
    captured: int = 0
    may_be_negative: bool = False  # set once an over-capture or force capture happens


@dataclass
class Model:
    users: dict[uuid.UUID, UserModel] = field(default_factory=dict)
    ach_in_transit: int = 0
    stripe_balance: int = 0
    stripe_fees: int = 0
    issuing_balance: int = 0
    processing: dict[str, tuple[uuid.UUID, int]] = field(default_factory=dict)  # pi -> (user, X)
    holds: dict[str, tuple[uuid.UUID, int]] = field(default_factory=dict)  # iauth -> (user, A)
    posted: list[tuple[uuid.UUID | None, recipes.EntrySpec]] = field(default_factory=list)


class LedgerMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.model = Model()
        self.seq = 0

    # --- helpers ---------------------------------------------------------------------------

    def next_id(self, prefix: str) -> str:
        self.seq += 1
        return f"{prefix}_{self.seq}"

    def post(self, user_id: uuid.UUID | None, *specs: recipes.EntrySpec) -> list[bool]:
        """Post specs in one transaction, under the user's wallet lock when a user is involved."""
        if user_id is None:
            with engine().begin() as conn:
                created = [recipes.post(conn, s).created for s in specs]
        else:
            with wallet_transaction(user_id, lock_timeout_ms=LOCK_MS, engine=engine()) as conn:
                created = [recipes.post(conn, s).created for s in specs]
        self.model.posted.extend((user_id, s) for s in specs)
        return created

    # --- setup -----------------------------------------------------------------------------

    @initialize()
    def setup(self) -> None:
        with engine().begin() as conn:
            conn.execute(text(f"TRUNCATE {APP_TABLES}"))
            ensure_platform_accounts(conn)
            for _ in range(2):
                user_id = uuid.uuid4()
                conn.execute(
                    text("INSERT INTO users (id, name) VALUES (:id, 'prop')"), {"id": user_id}
                )
                create_user_wallet(conn, user_id)
                self.model.users[user_id] = UserModel()

    def teardown(self) -> None:
        with engine().begin() as conn:
            conn.execute(text(f"TRUNCATE {APP_TABLES}"))

    # --- funding ---------------------------------------------------------------------------

    @rule(data=st.data(), amount=AMOUNTS)
    def ach_processing(self, data: st.DataObject, amount: int) -> None:
        user_id = data.draw(st.sampled_from(sorted(self.model.users)))
        pi = self.next_id("pi")
        assert self.post(user_id, recipes.ach_processing(user_id, pi, amount)) == [True]
        u = self.model.users[user_id]
        u.pending += amount
        u.funded += amount
        self.model.ach_in_transit += amount
        self.model.processing[pi] = (user_id, amount)

    @precondition(lambda self: self.model.processing)
    @rule(data=st.data())
    def ach_succeeded(self, data: st.DataObject) -> None:
        pi = data.draw(st.sampled_from(sorted(self.model.processing)))
        user_id, amount = self.model.processing.pop(pi)
        fee = data.draw(st.integers(min_value=0, max_value=min(amount - 1, 500)))
        assert self.post(user_id, recipes.ach_succeeded(user_id, pi, amount, fee)) == [True]
        u = self.model.users[user_id]
        u.pending -= amount
        u.available += amount
        self.model.ach_in_transit -= amount
        self.model.stripe_balance += amount - fee
        self.model.stripe_fees += fee

    @precondition(lambda self: self.model.processing)
    @rule(data=st.data())
    def ach_failed(self, data: st.DataObject) -> None:
        pi = data.draw(st.sampled_from(sorted(self.model.processing)))
        user_id, amount = self.model.processing.pop(pi)
        assert self.post(user_id, recipes.ach_failed(user_id, pi, amount)) == [True]
        u = self.model.users[user_id]
        u.pending -= amount
        u.funded -= amount
        self.model.ach_in_transit -= amount

    @rule(data=st.data(), amount=AMOUNTS)
    def ach_succeeded_before_processing(self, data: st.DataObject, amount: int) -> None:
        """Out of order: `succeeded` arrives first, so the handler catches up (PLAN.md §7.3)."""
        user_id = data.draw(st.sampled_from(sorted(self.model.users)))
        pi = self.next_id("pi")
        created = self.post(
            user_id,
            recipes.ach_processing(user_id, pi, amount),
            recipes.ach_succeeded(user_id, pi, amount, 0),
        )
        assert created == [True, True]
        u = self.model.users[user_id]
        u.available += amount
        u.funded += amount
        self.model.stripe_balance += amount

    @precondition(lambda self: self.model.stripe_balance > 0)
    @rule(data=st.data())
    def issuing_funding(self, data: st.DataObject) -> None:
        amount = data.draw(st.integers(min_value=1, max_value=self.model.stripe_balance))
        assert self.post(None, recipes.issuing_funding(self.next_id("tu"), amount)) == [True]
        self.model.stripe_balance -= amount
        self.model.issuing_balance += amount

    # --- spending --------------------------------------------------------------------------

    @rule(data=st.data(), amount=AMOUNTS)
    def authorize(self, data: st.DataObject, amount: int) -> None:
        """A purchase: approved (hold posted) only if the locked balance read covers it."""
        user_id = data.draw(st.sampled_from(sorted(self.model.users)))
        u = self.model.users[user_id]
        iauth = self.next_id("iauth")
        spec = recipes.auth_hold(user_id, iauth, amount)
        with wallet_transaction(user_id, lock_timeout_ms=LOCK_MS, engine=engine()) as conn:
            seen = available_balance(conn, user_id)
            assert seen == u.available, "balance read under the lock must match the model"
            approved = seen >= amount
            if approved:
                assert recipes.post(conn, spec).created
        if approved:
            self.model.posted.append((user_id, spec))
            u.available -= amount
            u.held += amount
            self.model.holds[iauth] = (user_id, amount)

    @precondition(lambda self: self.model.holds)
    @rule(data=st.data(), captured=AMOUNTS)
    def capture(self, data: st.DataObject, captured: int) -> None:
        """Exact, partial or over-capture, depending on the drawn amount."""
        iauth = data.draw(st.sampled_from(sorted(self.model.holds)))
        user_id, held = self.model.holds.pop(iauth)
        assert self.post(user_id, recipes.capture(user_id, iauth, held, captured)) == [True]
        u = self.model.users[user_id]
        u.held -= held
        u.available += held - captured
        u.captured += captured
        u.may_be_negative |= captured > held
        self.model.issuing_balance -= captured

    @rule(data=st.data(), amount=AMOUNTS)
    def force_capture(self, data: st.DataObject, amount: int) -> None:
        user_id = data.draw(st.sampled_from(sorted(self.model.users)))
        ipi = self.next_id("ipi")
        assert self.post(user_id, recipes.force_capture(user_id, ipi, amount)) == [True]
        u = self.model.users[user_id]
        u.available -= amount
        u.captured += amount
        u.may_be_negative = True
        self.model.issuing_balance -= amount

    @precondition(lambda self: self.model.holds)
    @rule(data=st.data())
    def expire(self, data: st.DataObject) -> None:
        iauth = data.draw(st.sampled_from(sorted(self.model.holds)))
        user_id, held = self.model.holds.pop(iauth)
        assert self.post(user_id, recipes.auth_release(user_id, iauth, held)) == [True]
        u = self.model.users[user_id]
        u.held -= held
        u.available += held

    # --- replays ---------------------------------------------------------------------------

    @precondition(lambda self: self.model.posted)
    @rule(data=st.data())
    def replay(self, data: st.DataObject) -> None:
        """Stripe redelivers any earlier event: nothing may be posted again (invariant 3)."""
        user_id, spec = data.draw(st.sampled_from(self.model.posted))
        before = len(self.model.posted)
        assert self.post(user_id, spec) == [False]
        del self.model.posted[before:]  # a replay is not a new posting

    # --- invariants ------------------------------------------------------------------------

    @invariant()
    def every_entry_balances(self) -> None:
        with engine().connect() as conn:
            unbalanced = conn.execute(
                text(
                    "SELECT entry_id FROM postings GROUP BY entry_id HAVING SUM(amount_minor) <> 0"
                )
            ).all()
            total = conn.execute(text("SELECT COALESCE(SUM(amount_minor), 0) FROM postings"))
            assert unbalanced == []
            assert total.scalar_one() == 0

    @invariant()
    def balances_match_the_model(self) -> None:
        m = self.model
        with engine().connect() as conn:
            for user_id, u in m.users.items():
                actual = wallet_balances(conn, user_id)
                assert (actual.pending_minor, actual.available_minor, actual.held_minor) == (
                    u.pending,
                    u.available,
                    u.held,
                )
                # Conservation: money in the wallet = funded and not failed - spent.
                assert actual.total_minor == u.funded - u.captured
                # Authorizations alone never overdraw; only over/force captures may.
                if not u.may_be_negative:
                    assert actual.available_minor >= 0
            assert balance(conn, PlatformAccount.ACH_IN_TRANSIT) == m.ach_in_transit
            assert balance(conn, PlatformAccount.STRIPE_BALANCE) == m.stripe_balance
            assert balance(conn, PlatformAccount.STRIPE_FEES) == m.stripe_fees
            assert balance(conn, PlatformAccount.ISSUING_BALANCE) == m.issuing_balance


TestLedgerProperties = LedgerMachine.TestCase
TestLedgerProperties.settings = settings(
    max_examples=int(os.environ.get("LEDGER_PROPERTY_EXAMPLES", "50")),
    stateful_step_count=30,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
