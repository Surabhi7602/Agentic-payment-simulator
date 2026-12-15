"""The database itself enforces the ledger's core rules (PLAN.md §6), even if app code is wrong."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import Connection, text
from sqlalchemy.exc import DBAPIError, IntegrityError

pytestmark = pytest.mark.db


def make_account(db: Connection, code: str, kind: str = "liability") -> uuid.UUID:
    account_id = uuid.uuid4()
    db.execute(
        text("INSERT INTO accounts (id, code, kind) VALUES (:id, :code, :kind)"),
        {"id": account_id, "code": f"{code}:{account_id}", "kind": kind},
    )
    return account_id


def make_entry(db: Connection, postings: list[tuple[uuid.UUID, int]]) -> uuid.UUID:
    entry_id = uuid.uuid4()
    db.execute(
        text("INSERT INTO journal_entries (id, idempotency_key, kind) VALUES (:id, :key, 'test')"),
        {"id": entry_id, "key": f"test:{entry_id}"},
    )
    for account_id, amount in postings:
        db.execute(
            text("INSERT INTO postings (entry_id, account_id, amount_minor) VALUES (:e, :a, :amt)"),
            {"e": entry_id, "a": account_id, "amt": amount},
        )
    return entry_id


def check_deferred_constraints(db: Connection) -> None:
    """Run the commit-time balance check now, without committing (the test still rolls back)."""
    db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


def test_balanced_entry_is_accepted(db: Connection) -> None:
    a, b = make_account(db, "a"), make_account(db, "b")
    make_entry(db, [(a, 500), (b, -500)])
    check_deferred_constraints(db)


def test_unbalanced_entry_is_rejected(db: Connection) -> None:
    a, b = make_account(db, "a"), make_account(db, "b")
    make_entry(db, [(a, 500), (b, -499)])
    with pytest.raises(DBAPIError, match="does not balance"):
        check_deferred_constraints(db)


def test_zero_amount_posting_is_rejected(db: Connection) -> None:
    a = make_account(db, "a")
    with pytest.raises(IntegrityError):
        make_entry(db, [(a, 0)])


@pytest.mark.parametrize(
    "statement", ["UPDATE postings SET amount_minor = 1", "DELETE FROM postings"]
)
def test_postings_are_append_only(db: Connection, statement: str) -> None:
    a, b = make_account(db, "a"), make_account(db, "b")
    entry_id = make_entry(db, [(a, 500), (b, -500)])
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text(f"{statement} WHERE entry_id = :e"), {"e": entry_id})


@pytest.mark.parametrize(
    "statement", ["UPDATE journal_entries SET description = 'x'", "DELETE FROM journal_entries"]
)
def test_journal_entries_are_append_only(db: Connection, statement: str) -> None:
    a, b = make_account(db, "a"), make_account(db, "b")
    entry_id = make_entry(db, [(a, 500), (b, -500)])
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text(f"{statement} WHERE id = :e"), {"e": entry_id})


def test_policy_audit_log_is_append_only(db: Connection) -> None:
    row_id = db.execute(
        text(
            "INSERT INTO policy_audit_log (request, decision, rules_evaluated, reason) "
            "VALUES ('{}', 'declined', '[]', 'test') RETURNING id"
        )
    ).scalar_one()
    with pytest.raises(DBAPIError, match="append-only"):
        db.execute(text("DELETE FROM policy_audit_log WHERE id = :id"), {"id": row_id})


def test_idempotency_key_is_unique(db: Connection) -> None:
    stmt = text("INSERT INTO journal_entries (id, idempotency_key, kind) VALUES (:id, 'k1', 't')")
    db.execute(stmt, {"id": uuid.uuid4()})
    with pytest.raises(IntegrityError):
        db.execute(stmt, {"id": uuid.uuid4()})


def test_funding_status_must_be_known(db: Connection) -> None:
    user_id = uuid.uuid4()
    db.execute(text("INSERT INTO users (id, name) VALUES (:id, 'Test')"), {"id": user_id})
    with pytest.raises(IntegrityError):
        db.execute(
            text(
                "INSERT INTO funding_transfers"
                " (id, user_id, idempotency_key, amount_minor, status) "
                "VALUES (:id, :u, 'k', 100, 'settled')"
            ),
            {"id": uuid.uuid4(), "u": user_id},
        )


def make_agent(db: Connection) -> uuid.UUID:
    user_id, agent_id = uuid.uuid4(), uuid.uuid4()
    db.execute(text("INSERT INTO users (id, name) VALUES (:id, 'Test')"), {"id": user_id})
    db.execute(
        text("INSERT INTO agents (id, user_id, name) VALUES (:id, :u, 'agent')"),
        {"id": agent_id, "u": user_id},
    )
    return agent_id


def make_request(db: Connection, agent_id: uuid.UUID) -> uuid.UUID:
    request_id = uuid.uuid4()
    db.execute(
        text(
            "INSERT INTO approval_requests"
            " (id, agent_id, merchant_name, amount_minor, request_expires_at)"
            " VALUES (:id, :a, 'Bookshop', 8000, now() + interval '1 day')"
        ),
        {"id": request_id, "a": agent_id},
    )
    return request_id


def test_approved_request_needs_a_grant_expiry(db: Connection) -> None:
    request_id = make_request(db, make_agent(db))
    with pytest.raises(IntegrityError):
        db.execute(
            text("UPDATE approval_requests SET status = 'approved' WHERE id = :id"),
            {"id": request_id},
        )


def test_grant_is_consumed_only_once(db: Connection) -> None:
    """The conditional update from PLAN.md §8: a second use finds no approved grant."""
    request_id = make_request(db, make_agent(db))
    db.execute(
        text(
            "UPDATE approval_requests SET status = 'approved',"
            " grant_expires_at = now() + interval '1 hour' WHERE id = :id"
        ),
        {"id": request_id},
    )
    use = text(
        "UPDATE approval_requests SET status = 'used', used_at = now(),"
        " used_by_authorization_id = :auth WHERE id = :id AND status = 'approved'"
    )
    assert db.execute(use, {"id": request_id, "auth": "iauth_1"}).rowcount == 1
    assert db.execute(use, {"id": request_id, "auth": "iauth_2"}).rowcount == 0
