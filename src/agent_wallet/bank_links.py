"""`link-bank`: connect a bank account and record the ACH mandate (PLAN.md §7.1 steps 1-3).

Order of work:
1. check the user exists;
2. Plaid: Sandbox bank login, its one account and balance;
3. show the mandate text and require acceptance (nothing is sent to Stripe before this);
4. Plaid: Stripe processor token;
5. Stripe: the user's customer (reused if they already have one), then a SetupIntent that
   saves the bank account and creates the mandate;
6. one DB transaction: insert the `bank_links` row with everything, including the mandate.

All external calls happen before the transaction (CLAUDE.md). If any step fails, nothing is
saved and the command can simply be run again; a leftover Sandbox login or Stripe customer
is harmless. The row touches no wallet accounts, so no wallet lock is needed.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from typing import Protocol

from sqlalchemy import Engine, text

from agent_wallet.rails.plaid_client import LinkedAccount, SandboxAccount
from agent_wallet.rails.stripe_ach import MandateAcceptance, SavedBankAccount
from agent_wallet.users import get_user

# What we report to Stripe about the acceptance. It happens at a local CLI, so the address is
# loopback; README: the CLI prompt is a sandbox stand-in for a real consent screen.
CLI_IP_ADDRESS = "127.0.0.1"
CLI_USER_AGENT = f"agent-wallet-cli/{version('agent-wallet')}"

MANDATE_TEMPLATE = """\
ACH DEBIT AUTHORIZATION
By accepting, you ({holder}) authorize agent-wallet to debit your {institution}
{account_name} account ending in {mask} by ACH, for each amount you request with
`agent-wallet fund`, to add money to your agent's wallet. A debit is made only when you
run that command. You can revoke this authorization at any time; revoking stops future
debits but does not reverse debits already made.
SANDBOX: no real money moves."""


class LinkBankError(RuntimeError):
    """Linking stopped before anything was saved."""


class UserNotFound(LinkBankError):
    pass


class MandateDeclined(LinkBankError):
    pass


class PlaidPort(Protocol):
    def link_sandbox_account(self, test_account: SandboxAccount) -> LinkedAccount: ...
    def stripe_processor_token(self, access_token: str, account_id: str) -> str: ...


class StripePort(Protocol):
    def create_customer(self, *, user_id: uuid.UUID, name: str) -> str: ...
    def save_bank_account(
        self,
        *,
        customer_id: str,
        account_holder_name: str,
        processor_token: str,
        mandate: MandateAcceptance,
        idempotency_key: str,
    ) -> SavedBankAccount: ...


# Shows the mandate text, returns True only on explicit acceptance.
MandatePrompt = Callable[[str], bool]


@dataclass(frozen=True)
class BankLink:
    id: uuid.UUID
    user_id: uuid.UUID
    institution_name: str
    account_name: str
    mask: str
    available_minor: int | None
    stripe_payment_method_id: str
    stripe_mandate_id: str


def mandate_text(holder: str, account: LinkedAccount) -> str:
    return MANDATE_TEMPLATE.format(
        holder=holder,
        institution=account.institution_name,
        account_name=account.account_name,
        mask=account.mask,
    )


def _existing_customer(engine: Engine, user_id: uuid.UUID) -> str | None:
    with engine.connect() as conn:
        return conn.execute(
            text(
                "SELECT stripe_customer_id FROM bank_links"
                " WHERE user_id = :user AND stripe_customer_id IS NOT NULL"
                " ORDER BY created_at LIMIT 1"
            ),
            {"user": user_id},
        ).scalar_one_or_none()


def link_bank(
    *,
    engine: Engine,
    user_id: uuid.UUID,
    plaid: PlaidPort,
    stripe_ach: StripePort,
    confirm_mandate: MandatePrompt,
    accepted_via: str,
    test_account: SandboxAccount = SandboxAccount.SUCCESS,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> BankLink:
    with engine.connect() as conn:
        user = get_user(conn, user_id)
    if user is None:
        raise UserNotFound(f"no user {user_id}; create one with `agent-wallet users create`")

    account = plaid.link_sandbox_account(test_account)

    text_shown = mandate_text(user.name, account)
    if not confirm_mandate(text_shown):
        raise MandateDeclined("authorization not accepted; nothing was saved")
    accepted_at = now()

    processor_token = plaid.stripe_processor_token(account.access_token, account.account_id)
    customer_id = _existing_customer(engine, user.id) or stripe_ach.create_customer(
        user_id=user.id, name=user.name
    )
    link_id = uuid.uuid4()
    acceptance = MandateAcceptance(ip_address=CLI_IP_ADDRESS, user_agent=CLI_USER_AGENT)
    saved = stripe_ach.save_bank_account(
        customer_id=customer_id,
        account_holder_name=user.name,
        processor_token=processor_token,
        mandate=acceptance,
        idempotency_key=f"bank_link:{link_id}",
    )

    context = {
        "accepted_via": accepted_via,
        "user_id": str(user.id),
        "ip_address": acceptance.ip_address,
        "user_agent": acceptance.user_agent,
        "stripe_setup_intent_id": saved.setup_intent_id,
        "institution": account.institution_name,
        "account_mask": account.mask,
        "test_account": test_account.value,
    }
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO bank_links (id, user_id, plaid_item_id, plaid_account_id,"
                " plaid_access_token, stripe_customer_id, stripe_payment_method_id,"
                " mandate_accepted_at, mandate_text, mandate_context, stripe_mandate_id)"
                " VALUES (:id, :user, :item, :account, :token, :customer, :pm,"
                " :accepted_at, :mandate_text, CAST(:context AS jsonb), :mandate)"
            ),
            {
                "id": link_id,
                "user": user.id,
                "item": account.item_id,
                "account": account.account_id,
                "token": account.access_token,
                "customer": customer_id,
                "pm": saved.payment_method_id,
                "accepted_at": accepted_at,
                "mandate_text": text_shown,
                "context": json.dumps(context),
                "mandate": saved.mandate_id,
            },
        )

    return BankLink(
        id=link_id,
        user_id=user.id,
        institution_name=account.institution_name,
        account_name=account.account_name,
        mask=account.mask,
        available_minor=account.available_minor,
        stripe_payment_method_id=saved.payment_method_id,
        stripe_mandate_id=saved.mandate_id,
    )
