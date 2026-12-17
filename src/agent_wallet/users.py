"""Users: the humans who own wallets. Creating one also creates their wallet accounts."""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import Connection, Engine, text

from agent_wallet.ledger.accounts import create_user_wallet, ensure_platform_accounts


@dataclass(frozen=True)
class User:
    id: uuid.UUID
    name: str


def create_user(engine: Engine, name: str) -> User:
    name = name.strip()
    if not name:
        raise ValueError("name must not be blank")
    user = User(id=uuid.uuid4(), name=name)
    with engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, name) VALUES (:id, :name)"),
            {"id": user.id, "name": user.name},
        )
        create_user_wallet(conn, user.id)
        ensure_platform_accounts(conn)
    return user


def get_user(conn: Connection, user_id: uuid.UUID) -> User | None:
    row = conn.execute(
        text("SELECT id, name FROM users WHERE id = :id"), {"id": user_id}
    ).one_or_none()
    return User(id=row.id, name=row.name) if row is not None else None
