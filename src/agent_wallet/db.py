"""Database engine and the per-user wallet lock (PLAN.md §6 "Concurrency control", ADR-003).

Every transaction that posts to any of a user's wallet accounts must run inside
`wallet_transaction(user_id, ...)`. It:

1. starts a transaction and checks it runs at READ COMMITTED (refuses anything else);
2. sets a lock wait limit;
3. locks the user's `wallet_available` account row, which stands for all of their wallet
   accounts;
4. records on the connection which user's wallet is locked, so `post_entry()` can refuse
   wallet postings made without the lock;
5. commits on success and rolls back on any error; either way the lock is released.

Why READ COMMITTED is required: the pattern is "lock, then compute SUM(postings)". At READ
COMMITTED each statement takes a fresh snapshot, so after waiting for the lock the SUM sees
the previous holder's committed postings. At REPEATABLE READ the snapshot is fixed before the
wait, so the SUM can show a stale balance and approve an overdraft, with no error from
Postgres. "Upgrading" the isolation level would therefore break this design.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from functools import lru_cache

from psycopg import errors as pg_errors
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import OperationalError

from agent_wallet.config import get_settings
from agent_wallet.ledger.accounts import WalletAccount, user_account_code

# Wait limits for the wallet lock (PLAN.md §6). On timeout, purchases are declined and
# webhooks return 500 so Stripe redelivers.
AUTHORIZATION_LOCK_TIMEOUT_MS = 500
AUTHORIZATION_STATEMENT_TIMEOUT_MS = 1500
WEBHOOK_LOCK_TIMEOUT_MS = 5000

REQUIRED_ISOLATION = "read committed"
_LOCKED_USER_KEY = "agent_wallet.locked_wallet_user_id"


class WalletLockError(Exception):
    """Base class for wallet-lock failures. Callers on the purchase path must decline."""


class IsolationLevelError(WalletLockError):
    """The transaction is not READ COMMITTED, so the wallet lock would not be safe."""


class WalletLockTimeout(WalletLockError):
    """Another transaction held the user's wallet lock for longer than the wait limit."""


class WalletNotFound(WalletLockError):
    """The user has no wallet_available account, so there is nothing to lock."""


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    return create_engine(get_settings().database_url, pool_pre_ping=True)


def wallet_lock_account_code(user_id: uuid.UUID) -> str:
    """The account row whose lock stands for the user's whole wallet."""
    return user_account_code(user_id, WalletAccount.AVAILABLE)


def locked_wallet_user(conn: Connection) -> uuid.UUID | None:
    """The user whose wallet lock this connection's current transaction holds, if any."""
    value = conn.info.get(_LOCKED_USER_KEY)
    return value if isinstance(value, uuid.UUID) else None


def _positive_ms(name: str, value: int) -> int:
    # SET LOCAL can't take bind parameters, so values are validated before formatting.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive number of milliseconds, got {value!r}")
    return value


@contextmanager
def wallet_transaction(
    user_id: uuid.UUID,
    *,
    lock_timeout_ms: int,
    statement_timeout_ms: int | None = None,
    engine: Engine | None = None,
) -> Iterator[Connection]:
    """Run a transaction holding `user_id`'s wallet lock. Yields the connection to use."""
    lock_timeout_ms = _positive_ms("lock_timeout_ms", lock_timeout_ms)
    if statement_timeout_ms is not None:
        statement_timeout_ms = _positive_ms("statement_timeout_ms", statement_timeout_ms)

    with (engine or get_engine()).connect() as conn, conn.begin():
        isolation = conn.execute(text("SHOW transaction_isolation")).scalar_one()
        if isolation != REQUIRED_ISOLATION:
            raise IsolationLevelError(
                f"wallet_transaction requires READ COMMITTED, got {isolation!r} "
                "(see ADR-003: higher levels let the lock approve overdrafts)"
            )

        conn.execute(text(f"SET LOCAL lock_timeout = '{lock_timeout_ms}ms'"))
        if statement_timeout_ms is not None:
            conn.execute(text(f"SET LOCAL statement_timeout = '{statement_timeout_ms}ms'"))

        try:
            locked = conn.execute(
                text("SELECT id FROM accounts WHERE code = :code FOR UPDATE"),
                {"code": wallet_lock_account_code(user_id)},
            ).first()
        except OperationalError as exc:
            if isinstance(exc.orig, pg_errors.LockNotAvailable):
                raise WalletLockTimeout(
                    f"wallet of user {user_id} stayed locked for over {lock_timeout_ms}ms"
                ) from exc
            raise
        if locked is None:
            raise WalletNotFound(f"user {user_id} has no wallet_available account")

        conn.info[_LOCKED_USER_KEY] = user_id
        try:
            yield conn
        finally:
            # The connection goes back to the pool; it must not still claim the lock.
            conn.info.pop(_LOCKED_USER_KEY, None)
