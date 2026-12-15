"""Chart of accounts, entry kinds, account creation and balance queries (PLAN.md §6).

Sign convention in the database: debit = positive, credit = negative; every entry sums to 0.
The balance functions here return *natural* balances, the numbers a person expects:
- asset and expense accounts: SUM(postings)
- liability and equity accounts (including every user wallet account): -SUM(postings)
So a user with $470 to spend has `wallet_available` = 47000, never -47000.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import StrEnum

from sqlalchemy import Connection, text

from agent_wallet.ledger.errors import UnknownAccount


class AccountKind(StrEnum):
    ASSET = "asset"
    LIABILITY = "liability"
    EQUITY = "equity"
    EXPENSE = "expense"


DEBIT_NORMAL = {AccountKind.ASSET, AccountKind.EXPENSE}


class WalletAccount(StrEnum):
    """The three accounts every user has (all liabilities: money the platform owes the user)."""

    PENDING = "wallet_pending"  # ACH initiated, not yet settled: not spendable (ADR-001)
    AVAILABLE = "wallet_available"  # spendable by the agent
    HELD = "wallet_held"  # reserved by approved, not yet captured authorizations


class PlatformAccount(StrEnum):
    ACH_IN_TRANSIT = "platform:ach_in_transit"
    STRIPE_BALANCE = "platform:stripe_balance"
    ISSUING_BALANCE = "platform:issuing_balance"
    STRIPE_FEES = "platform:stripe_fees"


PLATFORM_ACCOUNT_KINDS: dict[PlatformAccount, AccountKind] = {
    PlatformAccount.ACH_IN_TRANSIT: AccountKind.ASSET,
    PlatformAccount.STRIPE_BALANCE: AccountKind.ASSET,
    PlatformAccount.ISSUING_BALANCE: AccountKind.ASSET,
    PlatformAccount.STRIPE_FEES: AccountKind.EXPENSE,
}


class EntryKind(StrEnum):
    """Journal entry kinds, one per row of the PLAN.md §6 recipes table."""

    ACH_PROCESSING = "ach_processing"
    ACH_SUCCEEDED = "ach_succeeded"
    ACH_FAILED = "ach_failed"
    ISSUING_FUNDING = "issuing_funding"
    AUTH_HOLD = "auth_hold"
    CAPTURE = "capture"
    FORCE_CAPTURE = "force_capture"
    AUTH_RELEASE = "auth_release"


# Entries that count towards "spend today" (PLAN.md §6).
SPENDING_ENTRY_KINDS = (
    EntryKind.AUTH_HOLD,
    EntryKind.AUTH_RELEASE,
    EntryKind.CAPTURE,
    EntryKind.FORCE_CAPTURE,
)

USER_CODE_PREFIX = "user:"


def user_account_code(user_id: uuid.UUID, account: WalletAccount) -> str:
    return f"{USER_CODE_PREFIX}{user_id}:{account.value}"


def create_user_wallet(conn: Connection, user_id: uuid.UUID) -> None:
    """Create the user's three wallet accounts. Safe to call again."""
    for account in WalletAccount:
        conn.execute(
            text(
                "INSERT INTO accounts (id, code, kind, owner_id) VALUES (:id, :code, :kind, :owner)"
                " ON CONFLICT (code) DO NOTHING"
            ),
            {
                "id": uuid.uuid4(),
                "code": user_account_code(user_id, account),
                "kind": AccountKind.LIABILITY.value,
                "owner": user_id,
            },
        )


def ensure_platform_accounts(conn: Connection) -> None:
    """Create the platform accounts. Safe to call again."""
    for account, kind in PLATFORM_ACCOUNT_KINDS.items():
        conn.execute(
            text(
                "INSERT INTO accounts (id, code, kind) VALUES (:id, :code, :kind)"
                " ON CONFLICT (code) DO NOTHING"
            ),
            {"id": uuid.uuid4(), "code": account.value, "kind": kind.value},
        )


def balance(conn: Connection, code: str) -> int:
    """Natural balance of one account, in minor units."""
    row = conn.execute(
        text(
            "SELECT a.kind, COALESCE(SUM(p.amount_minor), 0) AS total"
            " FROM accounts a LEFT JOIN postings p ON p.account_id = a.id"
            " WHERE a.code = :code GROUP BY a.kind"
        ),
        {"code": code},
    ).first()
    if row is None:
        raise UnknownAccount(f"no account with code {code!r}")
    total = int(row.total)
    return total if AccountKind(row.kind) in DEBIT_NORMAL else -total


@dataclass(frozen=True)
class WalletBalances:
    pending_minor: int
    available_minor: int
    held_minor: int

    @property
    def total_minor(self) -> int:
        return self.pending_minor + self.available_minor + self.held_minor


def wallet_balances(conn: Connection, user_id: uuid.UUID) -> WalletBalances:
    return WalletBalances(
        pending_minor=balance(conn, user_account_code(user_id, WalletAccount.PENDING)),
        available_minor=balance(conn, user_account_code(user_id, WalletAccount.AVAILABLE)),
        held_minor=balance(conn, user_account_code(user_id, WalletAccount.HELD)),
    )


def available_balance(conn: Connection, user_id: uuid.UUID) -> int:
    """What the agent can spend. On the purchase path, call this only inside wallet_transaction."""
    return balance(conn, user_account_code(user_id, WalletAccount.AVAILABLE))


def spend_today(conn: Connection, user_id: uuid.UUID, *, now: datetime | None = None) -> int:
    """Net spending from the user's available balance in the current UTC day (PLAN.md §6).

    Holds count when approved; releases (expiry, unused part of a capture) take them back off;
    over-captures and force captures add their extra. With the ledger sign convention a
    posting of +X to wallet_available means X left it, so the sum is the spend.
    """
    current = (now or datetime.now(UTC)).astimezone(UTC)
    day_start = current.replace(hour=0, minute=0, second=0, microsecond=0)
    total = conn.execute(
        text(
            "SELECT COALESCE(SUM(p.amount_minor), 0)"
            " FROM postings p"
            " JOIN journal_entries e ON e.id = p.entry_id"
            " JOIN accounts a ON a.id = p.account_id"
            " WHERE a.code = :code AND e.kind = ANY(:kinds)"
            " AND e.created_at >= :start AND e.created_at < :end"
        ),
        {
            "code": user_account_code(user_id, WalletAccount.AVAILABLE),
            "kinds": [k.value for k in SPENDING_ENTRY_KINDS],
            "start": day_start,
            "end": day_start + timedelta(days=1),
        },
    ).scalar_one()
    return int(total)
