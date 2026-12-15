"""Ledger errors. All derive from LedgerError so callers can fail closed on any of them."""

from __future__ import annotations


class LedgerError(Exception):
    """Base class for every ledger error."""


class InvalidEntry(LedgerError):
    """The entry is malformed: too few postings, a zero or non-integer amount, unknown kind."""


class UnbalancedEntry(LedgerError):
    """The postings do not sum to zero."""


class UnknownAccount(LedgerError):
    """A posting names an account code that does not exist."""


class IdempotencyConflict(LedgerError):
    """The idempotency key was already used for an entry with different contents."""


class WalletNotLocked(LedgerError):
    """A posting touches a user's wallet, but this transaction does not hold that user's lock."""
