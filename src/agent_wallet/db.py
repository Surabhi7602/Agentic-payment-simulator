"""Database engine.

`wallet_transaction()`, the per-user wallet lock helper from PLAN.md §6 "Concurrency control"
(ADR-003), is added here in the next Phase 1 step.
"""

from __future__ import annotations

from functools import lru_cache

from sqlalchemy import Engine, create_engine

from agent_wallet.config import get_settings


@lru_cache(maxsize=1)
def get_engine() -> Engine:
    return create_engine(get_settings().database_url, pool_pre_ping=True)
