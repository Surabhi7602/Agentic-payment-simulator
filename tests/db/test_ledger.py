"""post_entry(), account creation and balance queries (PLAN.md §6)."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import Engine, text

from agent_wallet.db import wallet_transaction
from agent_wallet.ledger.accounts import (
    EntryKind,
    PlatformAccount,
    WalletAccount,
    available_balance,
    balance,
    create_user_wallet,
    ensure_platform_accounts,
    spend_today,
    user_account_code,
    wallet_balances,
)
from agent_wallet.ledger.errors import (
    IdempotencyConflict,
    InvalidEntry,
    LedgerError,
    UnbalancedEntry,
    UnknownAccount,
    WalletNotLocked,
)
from agent_wallet.ledger.service import Posting, post_entry

pytestmark = pytest.mark.db

LOCK_MS = 5000


def make_user(engine: Engine) -> uuid.UUID:
    user_id = uuid.uuid4()
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, name) VALUES (:id, 'Test')"), {"id": user_id})
        create_user_wallet(conn, user_id)
        ensure_platform_accounts(conn)
    return user_id


def w(user_id: uuid.UUID, account: WalletAccount) -> str:
    return user_account_code(user_id, account)


def fund(engine: Engine, user_id: uuid.UUID, amount: int, ref: str = "pi_test") -> None:
    """ACH processing then succeeded, using the PLAN.md §6 recipes (no fee)."""
    with wallet_transaction(user_id, lock_timeout_ms=LOCK_MS, engine=engine) as conn:
        post_entry(
            conn,
            idempotency_key=f"stripe:{ref}:processing",
            kind=EntryKind.ACH_PROCESSING,
            external_ref=ref,
            postings=[
                Posting(PlatformAccount.ACH_IN_TRANSIT, amount),
                Posting(w(user_id, WalletAccount.PENDING), -amount),
            ],
        )
        post_entry(
            conn,
            idempotency_key=f"stripe:{ref}:succeeded",
            kind=EntryKind.ACH_SUCCEEDED,
            external_ref=ref,
            postings=[
                Posting(PlatformAccount.STRIPE_BALANCE, amount),
                Posting(PlatformAccount.ACH_IN_TRANSIT, -amount),
                Posting(w(user_id, WalletAccount.PENDING), amount),
                Posting(w(user_id, WalletAccount.AVAILABLE), -amount),
            ],
        )


def hold_postings(user_id: uuid.UUID, amount: int) -> list[Posting]:
    return [
        Posting(w(user_id, WalletAccount.AVAILABLE), amount),
        Posting(w(user_id, WalletAccount.HELD), -amount),
    ]


def entry_count(engine: Engine) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text("SELECT count(*) FROM journal_entries")).scalar_one())


# --- accounts and balances ---------------------------------------------------------------


def test_new_wallet_is_empty_and_creation_is_repeatable(clean_db: Engine) -> None:
    user_id = make_user(clean_db)
    with clean_db.begin() as conn:
        create_user_wallet(conn, user_id)  # second call: no error, no duplicates
        ensure_platform_accounts(conn)
        assert wallet_balances(conn, user_id).total_minor == 0
        count = conn.execute(
            text("SELECT count(*) FROM accounts WHERE owner_id = :u"), {"u": user_id}
        ).scalar_one()
    assert count == 3


def test_funding_moves_money_from_pending_to_available_with_natural_signs(
    clean_db: Engine,
) -> None:
    user_id = make_user(clean_db)
    fund(clean_db, user_id, 50_000)
    with clean_db.connect() as conn:
        balances = wallet_balances(conn, user_id)
        assert balances.pending_minor == 0
        assert balances.available_minor == 50_000  # a liability, shown as a positive number
        assert balance(conn, PlatformAccount.STRIPE_BALANCE) == 50_000  # an asset
        assert balance(conn, PlatformAccount.ACH_IN_TRANSIT) == 0


def test_balance_of_unknown_account_is_an_error(clean_db: Engine) -> None:
    with clean_db.connect() as conn, pytest.raises(UnknownAccount):
        balance(conn, "user:nobody:wallet_available")


# --- validation ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("postings", "error"),
    [
        ([], InvalidEntry),
        ([("A", 100)], InvalidEntry),
        ([("A", 100), ("H", 0)], InvalidEntry),
        ([("A", 100), ("H", -99)], UnbalancedEntry),
        ([("A", True), ("H", -1)], InvalidEntry),
        ([("A", 1.0), ("H", -1.0)], InvalidEntry),
        ([("A", 100), ("nope", -100)], UnknownAccount),
    ],
)
def test_malformed_entries_are_rejected_before_writing(
    clean_db: Engine, postings: list[tuple[str, object]], error: type[Exception]
) -> None:
    user_id = make_user(clean_db)
    codes = {"A": w(user_id, WalletAccount.AVAILABLE), "H": w(user_id, WalletAccount.HELD)}
    built = [Posting(codes.get(c, c), amount) for c, amount in postings]  # type: ignore[arg-type]
    with (
        pytest.raises(error),
        wallet_transaction(user_id, lock_timeout_ms=LOCK_MS, engine=clean_db) as conn,
    ):
        post_entry(conn, idempotency_key="k", kind=EntryKind.AUTH_HOLD, postings=built)
    assert entry_count(clean_db) == 0


def test_unknown_entry_kind_is_rejected(clean_db: Engine) -> None:
    user_id = make_user(clean_db)
    with (
        pytest.raises(InvalidEntry, match="kind"),
        wallet_transaction(user_id, lock_timeout_ms=LOCK_MS, engine=clean_db) as conn,
    ):
        post_entry(
            conn,
            idempotency_key="k",
            kind="refund",  # type: ignore[arg-type]
            postings=hold_postings(user_id, 100),
        )


def test_must_be_called_inside_a_transaction(clean_db: Engine) -> None:
    with clean_db.connect() as conn, pytest.raises(LedgerError, match="inside a transaction"):
        post_entry(
            conn,
            idempotency_key="k",
            kind=EntryKind.ISSUING_FUNDING,
            postings=[
                Posting(PlatformAccount.ISSUING_BALANCE, 100),
                Posting(PlatformAccount.STRIPE_BALANCE, -100),
            ],
        )


# --- the wallet lock (ADR-003) ------------------------------------------------------------


def test_wallet_posting_without_the_lock_is_refused(clean_db: Engine) -> None:
    user_id = make_user(clean_db)
    with pytest.raises(WalletNotLocked), clean_db.begin() as conn:
        post_entry(
            conn,
            idempotency_key="k",
            kind=EntryKind.AUTH_HOLD,
            postings=hold_postings(user_id, 100),
        )


def test_holding_another_users_lock_does_not_count(clean_db: Engine) -> None:
    user_id, other_id = make_user(clean_db), make_user(clean_db)
    with (
        pytest.raises(WalletNotLocked),
        wallet_transaction(other_id, lock_timeout_ms=LOCK_MS, engine=clean_db) as conn,
    ):
        post_entry(
            conn,
            idempotency_key="k",
            kind=EntryKind.AUTH_HOLD,
            postings=hold_postings(user_id, 100),
        )


def test_platform_only_entry_needs_no_wallet_lock(clean_db: Engine) -> None:
    make_user(clean_db)
    with clean_db.begin() as conn:
        result = post_entry(
            conn,
            idempotency_key="issuing:topup_1",
            kind=EntryKind.ISSUING_FUNDING,
            postings=[
                Posting(PlatformAccount.ISSUING_BALANCE, 10_000),
                Posting(PlatformAccount.STRIPE_BALANCE, -10_000),
            ],
        )
    assert result.created


# --- idempotency --------------------------------------------------------------------------


def test_replaying_an_entry_ten_times_posts_once(clean_db: Engine) -> None:
    user_id = make_user(clean_db)
    fund(clean_db, user_id, 10_000)
    results = []
    for _ in range(10):
        with wallet_transaction(user_id, lock_timeout_ms=LOCK_MS, engine=clean_db) as conn:
            results.append(
                post_entry(
                    conn,
                    idempotency_key="stripe:iauth_1:hold",
                    kind=EntryKind.AUTH_HOLD,
                    external_ref="iauth_1",
                    postings=hold_postings(user_id, 3_000),
                )
            )
    assert [r.created for r in results] == [True] + [False] * 9
    assert len({r.entry_id for r in results}) == 1
    with clean_db.connect() as conn:
        assert wallet_balances(conn, user_id).available_minor == 7_000


@pytest.mark.parametrize(
    "change",
    ["amount", "kind", "external_ref"],
)
def test_reusing_a_key_for_different_contents_is_a_conflict(clean_db: Engine, change: str) -> None:
    user_id = make_user(clean_db)
    fund(clean_db, user_id, 10_000)
    original = {
        "idempotency_key": "stripe:iauth_1:hold",
        "kind": EntryKind.AUTH_HOLD,
        "external_ref": "iauth_1",
        "postings": hold_postings(user_id, 3_000),
    }
    altered = dict(original)
    if change == "amount":
        altered["postings"] = hold_postings(user_id, 3_001)
    elif change == "kind":
        altered["kind"] = EntryKind.AUTH_RELEASE
    else:
        altered["external_ref"] = "iauth_2"

    with wallet_transaction(user_id, lock_timeout_ms=LOCK_MS, engine=clean_db) as conn:
        post_entry(conn, **original)  # type: ignore[arg-type]
    with (
        pytest.raises(IdempotencyConflict),
        wallet_transaction(user_id, lock_timeout_ms=LOCK_MS, engine=clean_db) as conn,
    ):
        post_entry(conn, **altered)  # type: ignore[arg-type]


def test_same_key_posted_concurrently_is_written_once(clean_db: Engine) -> None:
    """Platform entries take no wallet lock; the unique key alone must settle the race."""
    make_user(clean_db)
    start = threading.Barrier(4)
    created: list[bool] = []
    errors: list[BaseException] = []

    def post() -> None:
        try:
            start.wait()
            with clean_db.begin() as conn:
                result = post_entry(
                    conn,
                    idempotency_key="issuing:topup_race",
                    kind=EntryKind.ISSUING_FUNDING,
                    postings=[
                        Posting(PlatformAccount.ISSUING_BALANCE, 500),
                        Posting(PlatformAccount.STRIPE_BALANCE, -500),
                    ],
                )
            created.append(result.created)
        except BaseException as exc:  # surfaced in the main thread below
            errors.append(exc)

    threads = [threading.Thread(target=post) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not errors, errors
    assert sorted(created) == [False, False, False, True]
    with clean_db.connect() as conn:
        assert balance(conn, PlatformAccount.ISSUING_BALANCE) == 500


# --- concurrency: the overdraft race (ADR-003) ---------------------------------------------


def test_concurrent_purchases_cannot_overdraw_the_wallet(clean_db: Engine) -> None:
    """$100 available, five $70 purchases at once: exactly one may be approved."""
    user_id = make_user(clean_db)
    fund(clean_db, user_id, 10_000)
    start = threading.Barrier(5)
    approved: list[int] = []
    errors: list[BaseException] = []

    def purchase(i: int) -> None:
        try:
            start.wait()
            with wallet_transaction(user_id, lock_timeout_ms=LOCK_MS, engine=clean_db) as conn:
                if available_balance(conn, user_id) >= 7_000:
                    post_entry(
                        conn,
                        idempotency_key=f"stripe:iauth_{i}:hold",
                        kind=EntryKind.AUTH_HOLD,
                        external_ref=f"iauth_{i}",
                        postings=hold_postings(user_id, 7_000),
                    )
                    approved.append(i)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=purchase, args=(i,)) for i in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)
    assert not errors, errors
    assert len(approved) == 1
    with clean_db.connect() as conn:
        balances = wallet_balances(conn, user_id)
    assert balances.available_minor == 3_000
    assert balances.held_minor == 7_000
    assert balances.total_minor == 10_000


# --- spend today ----------------------------------------------------------------------------


def test_spend_today_counts_holds_and_releases(clean_db: Engine) -> None:
    user_id = make_user(clean_db)
    fund(clean_db, user_id, 20_000)
    with wallet_transaction(user_id, lock_timeout_ms=LOCK_MS, engine=clean_db) as conn:
        post_entry(
            conn,
            idempotency_key="hold:1",
            kind=EntryKind.AUTH_HOLD,
            postings=hold_postings(user_id, 4_000),
        )
        post_entry(
            conn,
            idempotency_key="hold:2",
            kind=EntryKind.AUTH_HOLD,
            postings=hold_postings(user_id, 5_000),
        )
        assert spend_today(conn, user_id) == 9_000
        post_entry(
            conn,
            idempotency_key="release:2",
            kind=EntryKind.AUTH_RELEASE,
            postings=[
                Posting(w(user_id, WalletAccount.HELD), 5_000),
                Posting(w(user_id, WalletAccount.AVAILABLE), -5_000),
            ],
        )
        # The $200 funding earlier is not counted: only spending entry kinds are.
        assert spend_today(conn, user_id) == 4_000, "an expired hold stops counting"


def test_spend_today_resets_at_utc_midnight(clean_db: Engine) -> None:
    user_id = make_user(clean_db)
    fund(clean_db, user_id, 10_000)
    with wallet_transaction(user_id, lock_timeout_ms=LOCK_MS, engine=clean_db) as conn:
        post_entry(
            conn,
            idempotency_key="hold:1",
            kind=EntryKind.AUTH_HOLD,
            postings=hold_postings(user_id, 4_000),
        )
    tomorrow = datetime.now(UTC) + timedelta(days=1)
    with clean_db.connect() as conn:
        assert spend_today(conn, user_id) == 4_000
        assert spend_today(conn, user_id, now=tomorrow) == 0
