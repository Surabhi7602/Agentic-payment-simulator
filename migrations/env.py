"""Alembic environment.

Migrations are hand-written SQL; there are no ORM models to autogenerate from.
"""

from __future__ import annotations

from alembic import context
from sqlalchemy import create_engine

from agent_wallet.config import get_settings


def database_url() -> str:
    # `alembic -x db_url=...` overrides the configured URL (used to migrate the test database).
    return context.get_x_argument(as_dictionary=True).get("db_url") or get_settings().database_url


def run_migrations_offline() -> None:
    context.configure(url=database_url(), literal_binds=True)
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(database_url())
    with engine.connect() as connection:
        context.configure(connection=connection, transaction_per_migration=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
