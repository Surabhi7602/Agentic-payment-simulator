"""post_entry(): the ONLY code that writes journal entries and postings (PLAN.md §6).

Checks, in order, before anything is written:
1. the caller is inside a transaction;
2. the entry kind is known, there are at least 2 postings, every amount is a non-zero integer,
   and the amounts sum to zero (the database checks the sum again at commit);
3. every account exists and they share one currency;
4. any posting to a user's wallet is made while this transaction holds that user's wallet
   lock (ADR-003);
5. idempotency: the key is claimed with INSERT ... ON CONFLICT DO NOTHING. If it was already
   used, the stored entry is returned unchanged when it has the same contents, and
   IdempotencyConflict is raised when it doesn't (a silent no-op would hide bugs).
"""

from __future__ import annotations

import uuid
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass

from sqlalchemy import Connection, text

from agent_wallet.db import locked_wallet_user
from agent_wallet.ledger.accounts import EntryKind
from agent_wallet.ledger.errors import (
    IdempotencyConflict,
    InvalidEntry,
    LedgerError,
    UnbalancedEntry,
    UnknownAccount,
    WalletNotLocked,
)


@dataclass(frozen=True)
class Posting:
    account_code: str
    amount_minor: int  # debit = positive, credit = negative


@dataclass(frozen=True)
class PostResult:
    entry_id: uuid.UUID
    created: bool  # False when the idempotency key had already been posted (a replay)


@dataclass(frozen=True)
class _Account:
    id: uuid.UUID
    owner_id: uuid.UUID | None
    currency: str


def post_entry(
    conn: Connection,
    *,
    idempotency_key: str,
    kind: EntryKind,
    postings: Sequence[Posting],
    external_ref: str | None = None,
    description: str | None = None,
) -> PostResult:
    if not conn.in_transaction():
        raise LedgerError("post_entry must be called inside a transaction")
    _validate_shape(idempotency_key, kind, postings)
    accounts = _resolve_accounts(conn, postings)
    _require_wallet_locks(conn, accounts.values())

    entry_id = uuid.uuid4()
    claimed = conn.execute(
        text(
            "INSERT INTO journal_entries (id, idempotency_key, kind, external_ref, description)"
            " VALUES (:id, :key, :kind, :ref, :desc)"
            " ON CONFLICT (idempotency_key) DO NOTHING RETURNING id"
        ),
        {
            "id": entry_id,
            "key": idempotency_key,
            "kind": kind.value,
            "ref": external_ref,
            "desc": description,
        },
    ).first()

    if claimed is None:
        return _replay(conn, idempotency_key, kind, external_ref, postings, accounts)

    for posting in postings:
        account = accounts[posting.account_code]
        conn.execute(
            text(
                "INSERT INTO postings (entry_id, account_id, amount_minor, currency)"
                " VALUES (:entry, :account, :amount, :currency)"
            ),
            {
                "entry": entry_id,
                "account": account.id,
                "amount": posting.amount_minor,
                "currency": account.currency,
            },
        )
    return PostResult(entry_id=entry_id, created=True)


def _validate_shape(key: str, kind: EntryKind, postings: Sequence[Posting]) -> None:
    if not isinstance(key, str) or not key.strip():
        raise InvalidEntry("idempotency_key must be a non-empty string")
    if not isinstance(kind, EntryKind):
        raise InvalidEntry(f"unknown entry kind {kind!r}")
    if len(postings) < 2:
        raise InvalidEntry(f"an entry needs at least 2 postings, got {len(postings)}")
    for posting in postings:
        amount = posting.amount_minor
        # bool is a subclass of int; True must not count as 1 cent.
        if isinstance(amount, bool) or not isinstance(amount, int):
            raise InvalidEntry(f"amount must be an integer number of minor units, got {amount!r}")
        if amount == 0:
            raise InvalidEntry(f"zero-amount posting to {posting.account_code!r}")
    total = sum(p.amount_minor for p in postings)
    if total != 0:
        raise UnbalancedEntry(f"postings sum to {total}, not 0")


def _resolve_accounts(conn: Connection, postings: Sequence[Posting]) -> dict[str, _Account]:
    codes = sorted({p.account_code for p in postings})
    rows = conn.execute(
        text("SELECT id, code, owner_id, currency FROM accounts WHERE code = ANY(:codes)"),
        {"codes": codes},
    ).all()
    found = {row.code: _Account(row.id, row.owner_id, row.currency) for row in rows}
    missing = [code for code in codes if code not in found]
    if missing:
        raise UnknownAccount(f"unknown account(s): {', '.join(missing)}")
    currencies = {account.currency for account in found.values()}
    if len(currencies) != 1:
        raise InvalidEntry(f"postings mix currencies: {sorted(currencies)}")
    return found


def _require_wallet_locks(conn: Connection, accounts: Iterable[_Account]) -> None:
    owners = {a.owner_id for a in accounts if a.owner_id is not None}
    if not owners:
        return  # platform-only entry; no user wallet involved
    held = locked_wallet_user(conn)
    for owner in owners:
        if owner != held:
            raise WalletNotLocked(
                f"posting to the wallet of user {owner} requires wallet_transaction({owner})"
            )


def _replay(
    conn: Connection,
    key: str,
    kind: EntryKind,
    external_ref: str | None,
    postings: Sequence[Posting],
    accounts: dict[str, _Account],
) -> PostResult:
    existing = conn.execute(
        text("SELECT id, kind, external_ref FROM journal_entries WHERE idempotency_key = :key"),
        {"key": key},
    ).one()
    stored = Counter(
        (row.account_id, int(row.amount_minor))
        for row in conn.execute(
            text("SELECT account_id, amount_minor FROM postings WHERE entry_id = :id"),
            {"id": existing.id},
        )
    )
    requested = Counter((accounts[p.account_code].id, p.amount_minor) for p in postings)
    if existing.kind != kind.value or existing.external_ref != external_ref or stored != requested:
        raise IdempotencyConflict(f"idempotency key {key!r} was already used for a different entry")
    return PostResult(entry_id=existing.id, created=False)
