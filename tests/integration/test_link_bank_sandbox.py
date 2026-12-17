"""`link-bank` against the real Plaid and Stripe sandboxes. Run with `make test-integration`.

Skipped unless the sandbox keys are in .env. Creates a Plaid Sandbox login and a Stripe
test customer, payment method and mandate (no real money).
"""

from __future__ import annotations

import pytest
from sqlalchemy import Engine, text

from agent_wallet.bank_links import link_bank
from agent_wallet.config import ConfigError, get_settings
from agent_wallet.rails.plaid_client import PlaidClient
from agent_wallet.rails.stripe_ach import StripeACHClient
from agent_wallet.users import create_user

pytestmark = [pytest.mark.integration, pytest.mark.db]


@pytest.fixture
def clients() -> tuple[PlaidClient, StripeACHClient]:
    try:
        settings = get_settings()
        return PlaidClient(*settings.require_plaid()), StripeACHClient(
            settings.require_stripe_key()
        )
    except ConfigError as exc:
        pytest.skip(f"sandbox keys not configured: {exc}")


def test_link_bank_end_to_end(
    clean_db: Engine, clients: tuple[PlaidClient, StripeACHClient]
) -> None:
    plaid, stripe_ach = clients
    user = create_user(clean_db, "Integration Test")

    link = link_bank(
        engine=clean_db,
        user_id=user.id,
        plaid=plaid,
        stripe_ach=stripe_ach,
        confirm_mandate=lambda _: True,
        accepted_via="integration_test",
    )

    assert link.institution_name == "First Platypus Bank"
    assert link.mask == "6789"  # Stripe's success test account
    assert link.available_minor is not None and link.available_minor > 0
    assert link.stripe_payment_method_id.startswith("pm_")
    assert link.stripe_mandate_id.startswith("mandate_")
    with clean_db.connect() as conn:
        saved = conn.execute(
            text("SELECT stripe_mandate_id FROM bank_links WHERE id = :id"), {"id": link.id}
        ).scalar_one()
    assert saved == link.stripe_mandate_id
