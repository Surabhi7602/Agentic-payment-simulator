"""Plaid Sandbox client: only the calls `cli link-bank` and `cli fund` need (PLAN.md §7.1).

Sandbox only: the base URL is fixed to sandbox.plaid.com (and config.py refuses any other
PLAID_ENV). The bank login is created without Plaid's Link UI, as a *custom* Sandbox user
whose single checking account uses one of **Stripe's ACH test account numbers**. Stripe's
sandbox rejects any other account number, so Plaid's default `user_good` can't be used.

Balances: Plaid reports decimal dollars (e.g. 968.6). Responses are parsed with
`parse_float=Decimal` and converted to cents exactly; floats never touch money.

Secrets: the access token is a permanent key to the bank connection. It is excluded from
`repr` and never logged; errors carry Plaid's error type, code and message only.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any

from agent_wallet.money import dollars_to_minor

SANDBOX_URL = "https://sandbox.plaid.com"
FIRST_PLATYPUS_BANK = "ins_109508"  # non-OAuth Sandbox institution
SANDBOX_STARTING_BALANCE_DOLLARS = 1000
TIMEOUT_SECONDS = 30

# Stripe's ACH test bank accounts (routing 110000000). The outcome applies when Stripe debits.
STRIPE_TEST_ROUTING = "110000000"


class SandboxAccount(StrEnum):
    SUCCESS = "success"
    NO_ACCOUNT = "no_account"
    INSUFFICIENT_FUNDS = "insufficient_funds"
    ACCOUNT_CLOSED = "account_closed"
    DEBIT_NOT_AUTHORIZED = "debit_not_authorized"


STRIPE_TEST_ACCOUNT_NUMBERS: dict[SandboxAccount, str] = {
    SandboxAccount.SUCCESS: "000123456789",
    SandboxAccount.NO_ACCOUNT: "000111111116",
    SandboxAccount.INSUFFICIENT_FUNDS: "000222222227",
    SandboxAccount.ACCOUNT_CLOSED: "000111111113",
    SandboxAccount.DEBIT_NOT_AUTHORIZED: "000333333335",
}

# (url, JSON body) -> (HTTP status, parsed JSON). Injected in tests.
Transport = Callable[[str, dict[str, Any]], tuple[int, dict[str, Any]]]


class PlaidError(RuntimeError):
    """A Plaid API error. The message holds Plaid's error type/code/message, never secrets."""

    def __init__(self, path: str, error_type: str, error_code: str, message: str) -> None:
        super().__init__(f"Plaid {path} failed: {error_type}/{error_code}: {message}")
        self.error_type = error_type
        self.error_code = error_code


@dataclass(frozen=True)
class LinkedAccount:
    item_id: str
    access_token: str = field(repr=False)  # never print or log
    account_id: str
    institution_name: str
    account_name: str
    mask: str
    available_minor: int | None  # None if Plaid doesn't report an available balance


def _urllib_transport(url: str, body: dict[str, Any]) -> tuple[int, dict[str, Any]]:
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status, json.loads(response.read(), parse_float=Decimal)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            payload = json.loads(raw, parse_float=Decimal) if raw else {}
        except ValueError:
            payload = {}
        return exc.code, payload if isinstance(payload, dict) else {}


def sandbox_user_config(test_account: SandboxAccount) -> str:
    """The JSON "password" that defines a custom Plaid Sandbox user (one checking account)."""
    return json.dumps(
        {
            "override_accounts": [
                {
                    "type": "depository",
                    "subtype": "checking",
                    "starting_balance": SANDBOX_STARTING_BALANCE_DOLLARS,
                    "numbers": {
                        "account": STRIPE_TEST_ACCOUNT_NUMBERS[test_account],
                        "ach_routing": STRIPE_TEST_ROUTING,
                    },
                    "meta": {"name": "Checking"},
                }
            ]
        }
    )


def _available_minor(account: dict[str, Any]) -> int | None:
    value = account.get("balances", {}).get("available")
    return dollars_to_minor(value) if value is not None else None


class PlaidClient:
    def __init__(self, client_id: str, secret: str, *, transport: Transport | None = None) -> None:
        self._client_id = client_id
        self._secret = secret
        self._transport = transport or _urllib_transport

    def __repr__(self) -> str:
        return "PlaidClient(sandbox)"

    def _call(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        status, payload = self._transport(
            SANDBOX_URL + path, {"client_id": self._client_id, "secret": self._secret, **body}
        )
        if status != 200:
            raise PlaidError(
                path,
                str(payload.get("error_type", "UNKNOWN")),
                str(payload.get("error_code", f"HTTP_{status}")),
                str(payload.get("error_message", "no error message")),
            )
        return payload

    def link_sandbox_account(
        self, test_account: SandboxAccount = SandboxAccount.SUCCESS
    ) -> LinkedAccount:
        """Create a Sandbox bank login (no Link UI), exchange it, and read its one account."""
        public = self._call(
            "/sandbox/public_token/create",
            {
                "institution_id": FIRST_PLATYPUS_BANK,
                "initial_products": ["auth"],
                "options": {
                    "override_username": "user_custom",
                    "override_password": sandbox_user_config(test_account),
                },
            },
        )
        exchanged = self._call(
            "/item/public_token/exchange", {"public_token": public["public_token"]}
        )
        access_token = str(exchanged["access_token"])

        accounts = self._call("/accounts/balance/get", {"access_token": access_token})
        candidates = [
            a
            for a in accounts.get("accounts", [])
            if a.get("type") == "depository" and a.get("subtype") in ("checking", "savings")
        ]
        if len(candidates) != 1:
            raise PlaidError(
                "/accounts/balance/get",
                "LINK",
                "UNEXPECTED_ACCOUNTS",
                f"expected exactly one checking or savings account, found {len(candidates)}",
            )
        account = candidates[0]

        institution_id = accounts.get("item", {}).get("institution_id") or FIRST_PLATYPUS_BANK
        institution = self._call(
            "/institutions/get_by_id",
            {"institution_id": institution_id, "country_codes": ["US"]},
        )
        return LinkedAccount(
            item_id=str(exchanged["item_id"]),
            access_token=access_token,
            account_id=str(account["account_id"]),
            institution_name=str(institution["institution"]["name"]),
            account_name=str(account.get("name") or "Account"),
            mask=str(account.get("mask") or "????"),
            available_minor=_available_minor(account),
        )

    def available_balance_minor(self, access_token: str, account_id: str) -> int | None:
        """Real-time available balance in cents (used by `cli fund`'s pre-check)."""
        response = self._call(
            "/accounts/balance/get",
            {"access_token": access_token, "options": {"account_ids": [account_id]}},
        )
        for account in response.get("accounts", []):
            if account.get("account_id") == account_id:
                return _available_minor(account)
        raise PlaidError("/accounts/balance/get", "LINK", "ACCOUNT_NOT_FOUND", "account not found")

    def stripe_processor_token(self, access_token: str, account_id: str) -> str:
        """A token Stripe exchanges for the account's numbers (Plaid's Stripe integration)."""
        response = self._call(
            "/processor/token/create",
            {"access_token": access_token, "account_id": account_id, "processor": "stripe"},
        )
        return str(response["processor_token"])
