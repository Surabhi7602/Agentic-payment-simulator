"""Every posting recipe, for any amounts, produces a valid entry (no database needed)."""

from __future__ import annotations

import uuid

import pytest
from hypothesis import given
from hypothesis import strategies as st

from agent_wallet.ledger import recipes
from agent_wallet.ledger.accounts import WalletAccount, user_account_code

CENTS = st.integers(min_value=1, max_value=10**9)
USER = uuid.UUID(int=1)


def assert_valid(spec: recipes.EntrySpec) -> None:
    assert len(spec.postings) >= 2
    assert all(p.amount_minor != 0 for p in spec.postings)
    assert sum(p.amount_minor for p in spec.postings) == 0
    assert spec.idempotency_key.startswith("stripe:")


@given(amount=CENTS, fee_ratio=st.floats(min_value=0, max_value=0.999))
def test_funding_recipes_balance(amount: int, fee_ratio: float) -> None:
    fee = int(amount * fee_ratio)
    assert_valid(recipes.ach_processing(USER, "pi_1", amount))
    assert_valid(recipes.ach_succeeded(USER, "pi_1", amount, fee))
    assert_valid(recipes.ach_failed(USER, "pi_1", amount))
    assert_valid(recipes.issuing_funding("tu_1", amount))


@given(held=CENTS, captured=CENTS)
def test_spending_recipes_balance(held: int, captured: int) -> None:
    assert_valid(recipes.auth_hold(USER, "iauth_1", held))
    assert_valid(recipes.capture(USER, "iauth_1", held, captured))
    assert_valid(recipes.force_capture(USER, "ipi_1", captured))
    assert_valid(recipes.auth_release(USER, "iauth_1", held))


def amount_for(spec: recipes.EntrySpec, account: WalletAccount) -> int:
    code = user_account_code(USER, account)
    return sum(p.amount_minor for p in spec.postings if p.account_code == code)


@pytest.mark.parametrize(
    ("held", "captured", "available_change"),
    [
        (7_000, 7_000, 0),  # exact: nothing returns to available
        (7_000, 6_000, -1_000),  # partial: $10 goes back to available (credit = -)
        (7_000, 8_000, 1_000),  # over-capture: $10 extra comes out of available (debit = +)
    ],
)
def test_capture_cases(held: int, captured: int, available_change: int) -> None:
    spec = recipes.capture(USER, "iauth_1", held, captured)
    assert amount_for(spec, WalletAccount.HELD) == held  # the whole hold is cleared
    assert amount_for(spec, WalletAccount.AVAILABLE) == available_change


def test_keys_come_from_the_business_event_not_the_stripe_event() -> None:
    assert recipes.ach_succeeded(USER, "pi_9", 100).idempotency_key == "stripe:pi_9:succeeded"
    assert recipes.auth_hold(USER, "iauth_9", 100).idempotency_key == "stripe:iauth_9:hold"


@pytest.mark.parametrize("fee", [-1, 100, 101, True])
def test_invalid_fee_is_rejected(fee: int) -> None:
    with pytest.raises(ValueError, match="fee"):
        recipes.ach_succeeded(USER, "pi_1", 100, fee)


@pytest.mark.parametrize("amount", [0, -5, True, 1.5])
def test_invalid_amount_is_rejected(amount: int) -> None:
    with pytest.raises(ValueError, match="amount"):
        recipes.auth_hold(USER, "iauth_1", amount)
