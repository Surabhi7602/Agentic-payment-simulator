"""The Plaid Sandbox client, with a fake transport (no network)."""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

import pytest

from agent_wallet.rails.plaid_client import (
    FIRST_PLATYPUS_BANK,
    SANDBOX_URL,
    STRIPE_TEST_ACCOUNT_NUMBERS,
    STRIPE_TEST_ROUTING,
    PlaidClient,
    PlaidError,
    SandboxAccount,
    sandbox_user_config,
)

CLIENT_ID, SECRET = "client-id-123", "secret-do-not-leak"
ACCESS_TOKEN = "access-sandbox-do-not-leak"


def account(**overrides: Any) -> dict[str, Any]:
    base = {
        "account_id": "acc_1",
        "name": "Checking",
        "mask": "6789",
        "type": "depository",
        "subtype": "checking",
        "balances": {"available": Decimal("968.6"), "current": Decimal("1000")},
    }
    return {**base, **overrides}


class FakePlaid:
    """Answers each Plaid path like the Sandbox does; records every request."""

    def __init__(self, accounts: list[dict[str, Any]] | None = None) -> None:
        self.accounts = accounts if accounts is not None else [account()]
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.fail: dict[str, tuple[int, dict[str, Any]]] = {}

    def __call__(self, url: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        assert url.startswith(SANDBOX_URL + "/")
        path = url.removeprefix(SANDBOX_URL)
        self.calls.append((path, body))
        if path in self.fail:
            return self.fail[path]
        responses: dict[str, dict[str, Any]] = {
            "/sandbox/public_token/create": {"public_token": "public-sandbox-1"},
            "/item/public_token/exchange": {"access_token": ACCESS_TOKEN, "item_id": "item_1"},
            "/accounts/balance/get": {
                "accounts": self.accounts,
                "item": {"institution_id": FIRST_PLATYPUS_BANK},
            },
            "/institutions/get_by_id": {"institution": {"name": "First Platypus Bank"}},
            "/processor/token/create": {"processor_token": "processor-sandbox-1"},
        }
        return 200, responses[path]

    def body(self, path: str) -> dict[str, Any]:
        return next(b for p, b in self.calls if p == path)


def client(fake: FakePlaid) -> PlaidClient:
    return PlaidClient(CLIENT_ID, SECRET, transport=fake)


def test_link_sandbox_account() -> None:
    fake = FakePlaid()
    linked = client(fake).link_sandbox_account()

    assert linked.item_id == "item_1"
    assert linked.account_id == "acc_1"
    assert linked.institution_name == "First Platypus Bank"
    assert (linked.account_name, linked.mask) == ("Checking", "6789")
    assert linked.available_minor == 96_860  # $968.60, exact
    assert [p for p, _ in fake.calls] == [
        "/sandbox/public_token/create",
        "/item/public_token/exchange",
        "/accounts/balance/get",
        "/institutions/get_by_id",
    ]
    # Credentials go in the body of every call.
    assert all(b["client_id"] == CLIENT_ID and b["secret"] == SECRET for _, b in fake.calls)


@pytest.mark.parametrize("test_account", list(SandboxAccount))
def test_sandbox_user_uses_stripes_test_numbers(test_account: SandboxAccount) -> None:
    fake = FakePlaid()
    client(fake).link_sandbox_account(test_account)
    options = fake.body("/sandbox/public_token/create")["options"]
    assert options["override_username"] == "user_custom"
    (only,) = json.loads(options["override_password"])["override_accounts"]
    assert only["numbers"] == {
        "account": STRIPE_TEST_ACCOUNT_NUMBERS[test_account],
        "ach_routing": STRIPE_TEST_ROUTING,
    }


def test_each_test_account_has_a_distinct_number() -> None:
    assert len(set(STRIPE_TEST_ACCOUNT_NUMBERS.values())) == len(SandboxAccount)
    assert json.loads(sandbox_user_config(SandboxAccount.SUCCESS))  # valid JSON


def test_access_token_is_not_in_repr() -> None:
    linked = client(FakePlaid()).link_sandbox_account()
    assert ACCESS_TOKEN not in repr(linked)
    assert SECRET not in repr(client(FakePlaid()))


@pytest.mark.parametrize(
    "accounts",
    [
        [],
        [account(), account(account_id="acc_2", subtype="savings")],
        [account(type="credit", subtype="credit card")],
    ],
)
def test_needs_exactly_one_checking_or_savings_account(accounts: list[dict[str, Any]]) -> None:
    with pytest.raises(PlaidError, match="UNEXPECTED_ACCOUNTS"):
        client(FakePlaid(accounts)).link_sandbox_account()


def test_missing_available_balance_is_none() -> None:
    fake = FakePlaid([account(balances={"available": None, "current": Decimal("5")})])
    assert client(fake).link_sandbox_account().available_minor is None


def test_plaid_errors_carry_code_but_no_secrets() -> None:
    fake = FakePlaid()
    fake.fail["/processor/token/create"] = (
        400,
        {
            "error_type": "INVALID_INPUT",
            "error_code": "INVALID_PRODUCT",
            "error_message": "not enabled for the Stripe integration",
        },
    )
    with pytest.raises(PlaidError) as caught:
        client(fake).stripe_processor_token(ACCESS_TOKEN, "acc_1")
    message = str(caught.value)
    assert "INVALID_PRODUCT" in message
    assert caught.value.error_code == "INVALID_PRODUCT"
    assert SECRET not in message and ACCESS_TOKEN not in message


def test_error_without_a_body_still_raises() -> None:
    fake = FakePlaid()
    fake.fail["/item/public_token/exchange"] = (500, {})
    with pytest.raises(PlaidError, match="HTTP_500"):
        client(fake).link_sandbox_account()


def test_processor_token_requests_stripe() -> None:
    fake = FakePlaid()
    assert client(fake).stripe_processor_token(ACCESS_TOKEN, "acc_1") == "processor-sandbox-1"
    body = fake.body("/processor/token/create")
    assert body["processor"] == "stripe"
    assert (body["access_token"], body["account_id"]) == (ACCESS_TOKEN, "acc_1")


def test_available_balance_for_one_account() -> None:
    fake = FakePlaid()
    assert client(fake).available_balance_minor(ACCESS_TOKEN, "acc_1") == 96_860
    with pytest.raises(PlaidError, match="ACCOUNT_NOT_FOUND"):
        client(fake).available_balance_minor(ACCESS_TOKEN, "acc_missing")
