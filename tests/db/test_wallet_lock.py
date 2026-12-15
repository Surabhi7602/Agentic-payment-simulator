"""wallet_transaction(): the per-user wallet lock (PLAN.md §6, ADR-003).

These tests need data that other connections can see, so they commit it and clean up
afterwards instead of using the rolled-back `db` fixture.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterator

import pytest
from sqlalchemy import Connection, Engine, RootTransaction, text

from agent_wallet.db import (
    IsolationLevelError,
    WalletLockTimeout,
    WalletNotFound,
    locked_wallet_user,
    wallet_lock_account_code,
    wallet_transaction,
)

pytestmark = pytest.mark.db


def _create_user_with_wallet(engine: Engine) -> uuid.UUID:
    user_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, name) VALUES (:id, 'lock-test')"), {"id": user_id}
        )
        conn.execute(
            text(
                "INSERT INTO accounts (id, code, kind, owner_id)"
                " VALUES (:id, :code, 'liability', :u)"
            ),
            {"id": uuid.uuid4(), "code": wallet_lock_account_code(user_id), "u": user_id},
        )
    return user_id


def _delete_user(engine: Engine, user_id: uuid.UUID) -> None:
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM accounts WHERE owner_id = :u"), {"u": user_id})
        conn.execute(text("DELETE FROM agents WHERE user_id = :u"), {"u": user_id})
        conn.execute(text("DELETE FROM users WHERE id = :u"), {"u": user_id})


@pytest.fixture
def user(db_engine: Engine) -> Iterator[uuid.UUID]:
    user_id = _create_user_with_wallet(db_engine)
    yield user_id
    _delete_user(db_engine, user_id)


@pytest.fixture
def other_user(db_engine: Engine) -> Iterator[uuid.UUID]:
    user_id = _create_user_with_wallet(db_engine)
    yield user_id
    _delete_user(db_engine, user_id)


def _hold_lock(engine: Engine, user_id: uuid.UUID) -> tuple[Connection, RootTransaction]:
    """Open a separate transaction that holds the user's wallet lock until closed."""
    conn = engine.connect()
    trans = conn.begin()
    conn.execute(
        text("SELECT 1 FROM accounts WHERE code = :c FOR UPDATE"),
        {"c": wallet_lock_account_code(user_id)},
    )
    return conn, trans


def test_lock_is_recorded_while_held_and_cleared_after(db_engine: Engine, user: uuid.UUID) -> None:
    with wallet_transaction(user, lock_timeout_ms=500, engine=db_engine) as conn:
        assert locked_wallet_user(conn) == user
    # The underlying connection goes back to the pool; reused, it must not claim the lock.
    with db_engine.connect() as reused:
        assert locked_wallet_user(reused) is None


@pytest.mark.parametrize("level", ["REPEATABLE READ", "SERIALIZABLE"])
def test_refuses_any_isolation_other_than_read_committed(
    db_engine: Engine, user: uuid.UUID, level: str
) -> None:
    """Guards ADR-003: raising the isolation level would let the lock approve overdrafts."""
    raised = db_engine.execution_options(isolation_level=level)
    with (
        pytest.raises(IsolationLevelError, match="READ COMMITTED"),
        wallet_transaction(user, lock_timeout_ms=500, engine=raised),
    ):
        pytest.fail("must not get here")


def test_times_out_when_another_transaction_holds_the_lock(
    db_engine: Engine, user: uuid.UUID
) -> None:
    holder, trans = _hold_lock(db_engine, user)
    try:
        started = time.monotonic()
        with (
            pytest.raises(WalletLockTimeout),
            wallet_transaction(user, lock_timeout_ms=200, engine=db_engine),
        ):
            pytest.fail("must not get the lock")
        assert time.monotonic() - started < 2, "should give up after ~200ms, not hang"
    finally:
        trans.rollback()
        holder.close()


def test_different_users_do_not_block_each_other(
    db_engine: Engine, user: uuid.UUID, other_user: uuid.UUID
) -> None:
    holder, trans = _hold_lock(db_engine, user)
    try:
        with wallet_transaction(other_user, lock_timeout_ms=200, engine=db_engine) as conn:
            assert locked_wallet_user(conn) == other_user
    finally:
        trans.rollback()
        holder.close()


def test_error_rolls_back_and_releases_the_lock(db_engine: Engine, user: uuid.UUID) -> None:
    agent_id = uuid.uuid4()
    with (
        pytest.raises(RuntimeError, match="boom"),
        wallet_transaction(user, lock_timeout_ms=500, engine=db_engine) as conn,
    ):
        conn.execute(
            text("INSERT INTO agents (id, user_id, name) VALUES (:id, :u, 'rolled-back')"),
            {"id": agent_id, "u": user},
        )
        raise RuntimeError("boom")

    with wallet_transaction(user, lock_timeout_ms=200, engine=db_engine) as conn:
        found = conn.execute(text("SELECT count(*) FROM agents WHERE id = :id"), {"id": agent_id})
        assert found.scalar_one() == 0, "work inside the failed block must be rolled back"


def test_success_commits(db_engine: Engine, user: uuid.UUID) -> None:
    agent_id = uuid.uuid4()
    with wallet_transaction(user, lock_timeout_ms=500, engine=db_engine) as conn:
        conn.execute(
            text("INSERT INTO agents (id, user_id, name) VALUES (:id, :u, 'committed')"),
            {"id": agent_id, "u": user},
        )
    with db_engine.connect() as conn:
        found = conn.execute(text("SELECT count(*) FROM agents WHERE id = :id"), {"id": agent_id})
        assert found.scalar_one() == 1


def test_missing_wallet_is_an_error_not_a_silent_no_lock(db_engine: Engine) -> None:
    with (
        pytest.raises(WalletNotFound),
        wallet_transaction(uuid.uuid4(), lock_timeout_ms=200, engine=db_engine),
    ):
        pytest.fail("must not get here")


def test_waiter_sees_what_the_previous_holder_committed(db_engine: Engine, user: uuid.UUID) -> None:
    """The READ COMMITTED property the design depends on (ADR-003).

    The second transaction starts waiting for the lock *before* the first commits. Once it gets
    the lock, its next read must include the first transaction's committed write. This is what
    makes "lock, then SUM(postings)" see the previous purchase's hold.
    """
    agent_id = uuid.uuid4()
    first_has_lock = threading.Event()

    def first() -> None:
        with wallet_transaction(user, lock_timeout_ms=2000, engine=db_engine) as conn:
            first_has_lock.set()
            time.sleep(0.3)  # the second transaction is now waiting for the lock
            conn.execute(
                text("INSERT INTO agents (id, user_id, name) VALUES (:id, :u, 'written-first')"),
                {"id": agent_id, "u": user},
            )

    thread = threading.Thread(target=first)
    thread.start()
    try:
        assert first_has_lock.wait(timeout=5)
        with wallet_transaction(user, lock_timeout_ms=5000, engine=db_engine) as conn:
            seen = conn.execute(
                text("SELECT count(*) FROM agents WHERE id = :id"), {"id": agent_id}
            ).scalar_one()
        assert seen == 1, "after waiting for the lock, the read must see the committed write"
    finally:
        thread.join(timeout=10)


@pytest.mark.parametrize("bad", [0, -5, True, 1.5])
def test_rejects_invalid_timeouts(db_engine: Engine, bad: object) -> None:
    with (
        pytest.raises(ValueError, match="lock_timeout_ms"),
        wallet_transaction(uuid.uuid4(), lock_timeout_ms=bad, engine=db_engine),  # type: ignore[arg-type]
    ):
        pytest.fail("must not get here")
