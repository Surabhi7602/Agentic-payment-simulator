"""Stripe side of ACH: customer, and saving a Plaid-linked bank account with its mandate.

A SetupIntent, created and confirmed in one call with the Plaid processor token and the
mandate acceptance, gives a reusable `us_bank_account` PaymentMethod and a Mandate (Stripe's
"Plaid processor token" guide). `cli fund` reuses both for every debit.

**Preview API version:** passing a Plaid token (`payment_method_data.us_bank_account.
external_token`) is a Stripe preview feature, rejected unless the request sends a `.preview`
Stripe-Version. Only the SetupIntent call uses it; everything else uses the account default.
Preview features can change: if this call starts failing, check Stripe's guide first.

No database access here, and nothing here is called inside a DB transaction.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, cast

import stripe

PLAID_TOKEN_API_VERSION = "2026-10-28.preview"


class BankSetupFailed(RuntimeError):
    """Stripe did not save the bank account (the SetupIntent didn't succeed)."""


@dataclass(frozen=True)
class MandateAcceptance:
    """What we tell Stripe about how the customer accepted (an online acceptance)."""

    ip_address: str
    user_agent: str


@dataclass(frozen=True)
class SavedBankAccount:
    setup_intent_id: str
    payment_method_id: str
    mandate_id: str
    bank_name: str | None
    last4: str | None


def _id(value: object) -> str | None:
    """Stripe fields may be an id string or an expanded object; return the id either way."""
    if value is None:
        return None
    return value if isinstance(value, str) else str(getattr(value, "id", None) or "") or None


class StripeACHClient:
    def __init__(self, api_key: str) -> None:
        self._client = stripe.StripeClient(api_key)
        self._preview = stripe.StripeClient(api_key, stripe_version=PLAID_TOKEN_API_VERSION)

    def __repr__(self) -> str:
        return "StripeACHClient(test)"

    def create_customer(self, *, user_id: uuid.UUID, name: str) -> str:
        customer = self._client.v1.customers.create(
            params={"name": name, "metadata": {"user_id": str(user_id)}},
            # A re-run within Stripe's idempotency window returns the same customer.
            options={"idempotency_key": f"customer:{user_id}"},
        )
        return customer.id

    def save_bank_account(
        self,
        *,
        customer_id: str,
        account_holder_name: str,
        processor_token: str,
        mandate: MandateAcceptance,
        idempotency_key: str,
    ) -> SavedBankAccount:
        params: dict[str, Any] = {
            "customer": customer_id,
            "automatic_payment_methods": {"enabled": True, "allow_redirects": "never"},
            "payment_method_data": {
                "type": "us_bank_account",
                "us_bank_account": {
                    "external_token": {
                        "type": "plaid_processor_token",
                        "plaid_processor_token": processor_token,
                    }
                },
                "billing_details": {"name": account_holder_name},
            },
            "mandate_data": {
                "customer_acceptance": {
                    "type": "online",
                    "online": {"ip_address": mandate.ip_address, "user_agent": mandate.user_agent},
                }
            },
            "confirm": True,
        }
        # The preview parameter isn't in the SDK's typed params, hence the cast.
        intent = self._preview.v1.setup_intents.create(
            params=cast(Any, params), options={"idempotency_key": idempotency_key}
        )
        payment_method_id, mandate_id = _id(intent.payment_method), _id(intent.mandate)
        if intent.status != "succeeded" or payment_method_id is None or mandate_id is None:
            error = intent.last_setup_error
            detail = f": {error.code}" if error is not None and error.code else ""
            raise BankSetupFailed(f"SetupIntent {intent.id} ended as {intent.status}{detail}")

        method = self._client.v1.payment_methods.retrieve(payment_method_id)
        bank = method.us_bank_account
        return SavedBankAccount(
            setup_intent_id=intent.id,
            payment_method_id=payment_method_id,
            mandate_id=mandate_id,
            bank_name=bank.bank_name if bank is not None else None,
            last4=bank.last4 if bank is not None else None,
        )
