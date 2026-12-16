"""Shared fixtures. DB tests use the separate `wallet_test` database (see `make test`)."""

from __future__ import annotations

import os
from collections.abc import Iterator

import pytest
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import OperationalError

DEFAULT_TEST_DATABASE_URL = "postgresql+psycopg://wallet:wallet@localhost:5432/wallet_test"


@pytest.fixture(scope="session")
def db_engine() -> Iterator[Engine]:
    url = os.environ.get("TEST_DATABASE_URL", DEFAULT_TEST_DATABASE_URL)
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            conn.execute(text("SELECT 1 FROM alembic_version"))
    except OperationalError:
        pytest.skip("test database not reachable: run `make up`, then `make test`")
    yield engine
    engine.dispose()


@pytest.fixture
def db(db_engine: Engine) -> Iterator[Connection]:
    """A connection inside a transaction that is always rolled back, so tests leave no data."""
    with db_engine.connect() as conn:
        trans = conn.begin()
        try:
            yield conn
        finally:
            trans.rollback()


APP_TABLES = (
    "approval_requests, policy_audit_log, authorizations, funding_transfers, bank_links, "
    "agents, users, postings, journal_entries, accounts"
)


@pytest.fixture
def clean_db(db_engine: Engine) -> Iterator[Engine]:
    """For tests that must commit (e.g. several connections). Empties the test DB before and after.

    TRUNCATE is used because the ledger tables reject DELETE (append-only triggers fire per row;
    TRUNCATE is a separate statement-level operation). Only ever run against the test database.
    """

    def truncate() -> None:
        with db_engine.begin() as conn:
            conn.execute(text(f"TRUNCATE {APP_TABLES}"))

    truncate()
    yield db_engine
    truncate()
