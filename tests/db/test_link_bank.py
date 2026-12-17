"""`link-bank` against real Postgres with fake Plaid and Stripe (PLAN.md §7.1 steps 1-3)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import Engine, text
from typer.testing import CliRunner

from agent_wallet import cli
from agent_wallet.bank_links import (
    CLI_IP_ADDRESS,
    CLI_USER_AGENT,
    BankLink,
    MandateDeclined,
    UserNotFound,
    link_bank,
)
from agent_wallet.rails.plaid_client import LinkedAccount, SandboxAccount
from agent_wallet.rails.stripe_ach import BankSetupFailed, MandateAcceptance, SavedBankAccount
from agent_wallet.users import create_user

pytestmark = pytest.mark.db

ACCESS_TOKEN = "access-sandbox-secret-token"


class FakePlaid:
    def __init__(self) -> None:
        self.linked: list[SandboxAccount] = []
        self.token_requests = 0

    def link_sandbox_account(self, test_account: SandboxAccount) -> LinkedAccount:
        self.linked.append(test_account)
        return LinkedAccount(
            item_id=f"item_{len(self.linked)}",
            access_token=ACCESS_TOKEN,
            account_id=f"acc_{len(self.linked)}",
            institution_name="First Platypus Bank",
            account_name="Checking",
            mask="6789",
            available_minor=96_860,
        )

    def stripe_processor_token(self, access_token: str, account_id: str) -> str:
        assert access_token == ACCESS_TOKEN
        self.token_requests += 1
        return f"processor-sandbox-{account_id}"


class FakeStripe:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.customers: list[str] = []
        self.saved: list[dict[str, Any]] = []

    def create_customer(self, *, user_id: uuid.UUID, name: str) -> str:
        self.customers.append(name)
        return f"cus_{len(self.customers)}"

    def save_bank_account(
        self,
        *,
        customer_id: str,
        account_holder_name: str,
        processor_token: str,
        mandate: MandateAcceptance,
        idempotency_key: str,
    ) -> SavedBankAccount:
        if self.fail:
            raise BankSetupFailed("SetupIntent seti_x ended as requires_payment_method")
        n = len(self.saved) + 1
        self.saved.append(
            {
                "customer": customer_id,
                "token": processor_token,
                "mandate": mandate,
                "key": idempotency_key,
            }
        )
        return SavedBankAccount(
            setup_intent_id=f"seti_{n}",
            payment_method_id=f"pm_{n}",
            mandate_id=f"mandate_{n}",
            bank_name="STRIPE TEST BANK",
            last4="6789",
        )


def accept(_: str) -> bool:
    return True


def decline(_: str) -> bool:
    return False


@pytest.fixture
def engine(clean_db: Engine) -> Iterator[Engine]:
    yield clean_db


def links(engine: Engine) -> list[Any]:
    with engine.connect() as conn:
        return list(conn.execute(text("SELECT * FROM bank_links ORDER BY created_at")))


def do_link(
    engine: Engine, user_id: uuid.UUID, plaid: FakePlaid, stripe: FakeStripe, **kw: Any
) -> BankLink:
    return link_bank(
        engine=engine,
        user_id=user_id,
        plaid=plaid,
        stripe_ach=stripe,
        confirm_mandate=kw.pop("confirm", accept),
        accepted_via=kw.pop("accepted_via", "cli_prompt"),
        **kw,
    )


# --- success --------------------------------------------------------------------------------


def test_link_saves_everything_in_one_row(engine: Engine) -> None:
    user = create_user(engine, "Priya")
    plaid, stripe = FakePlaid(), FakeStripe()
    shown: list[str] = []

    link = do_link(engine, user.id, plaid, stripe, confirm=lambda t: shown.append(t) or True)

    (row,) = links(engine)
    assert row.id == link.id and row.user_id == user.id
    assert (row.plaid_item_id, row.plaid_account_id) == ("item_1", "acc_1")
    assert row.plaid_access_token == ACCESS_TOKEN
    assert (row.stripe_customer_id, row.stripe_payment_method_id) == ("cus_1", "pm_1")
    assert row.stripe_mandate_id == "mandate_1"
    # The mandate: when, the exact text shown, and how.
    assert row.mandate_accepted_at is not None
    assert row.mandate_text == shown[0]
    assert "Priya" in row.mandate_text and "6789" in row.mandate_text
    assert row.mandate_context["accepted_via"] == "cli_prompt"
    assert row.mandate_context["ip_address"] == CLI_IP_ADDRESS
    assert row.mandate_context["user_agent"] == CLI_USER_AGENT
    assert row.mandate_context["stripe_setup_intent_id"] == "seti_1"
    # The same acceptance details were sent to Stripe.
    assert stripe.saved[0]["mandate"] == MandateAcceptance(CLI_IP_ADDRESS, CLI_USER_AGENT)
    assert stripe.saved[0]["key"] == f"bank_link:{link.id}"


def test_second_link_reuses_the_stripe_customer(engine: Engine) -> None:
    user = create_user(engine, "Priya")
    plaid, stripe = FakePlaid(), FakeStripe()
    do_link(engine, user.id, plaid, stripe)
    do_link(engine, user.id, plaid, stripe, test_account=SandboxAccount.NO_ACCOUNT)

    assert stripe.customers == ["Priya"]  # created once
    assert [r.stripe_customer_id for r in links(engine)] == ["cus_1", "cus_1"]
    assert plaid.linked == [SandboxAccount.SUCCESS, SandboxAccount.NO_ACCOUNT]


# --- nothing saved, and nothing sent to Stripe, unless every step succeeds --------------------


def test_declined_mandate_saves_nothing_and_never_reaches_stripe(engine: Engine) -> None:
    user = create_user(engine, "Priya")
    plaid, stripe = FakePlaid(), FakeStripe()
    with pytest.raises(MandateDeclined):
        do_link(engine, user.id, plaid, stripe, confirm=decline)
    assert links(engine) == []
    assert plaid.token_requests == 0
    assert stripe.customers == [] and stripe.saved == []


def test_unknown_user_stops_before_plaid(engine: Engine) -> None:
    plaid = FakePlaid()
    with pytest.raises(UserNotFound):
        do_link(engine, uuid.uuid4(), plaid, FakeStripe())
    assert plaid.linked == []


def test_stripe_failure_saves_nothing(engine: Engine) -> None:
    user = create_user(engine, "Priya")
    with pytest.raises(BankSetupFailed):
        do_link(engine, user.id, FakePlaid(), FakeStripe(fail=True))
    assert links(engine) == []


# --- CLI ------------------------------------------------------------------------------------


@pytest.fixture
def run_cli(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[CliRunner, FakePlaid, FakeStripe]]:
    plaid, stripe = FakePlaid(), FakeStripe()
    monkeypatch.setattr(cli, "get_engine", lambda: engine)
    monkeypatch.setattr(cli, "_plaid_client", lambda: plaid)
    monkeypatch.setattr(cli, "_stripe_ach", lambda: stripe)
    yield CliRunner(), plaid, stripe


def test_cli_users_create_then_link_with_prompt(
    run_cli: tuple[CliRunner, FakePlaid, FakeStripe], engine: Engine
) -> None:
    runner, _, _ = run_cli
    created = runner.invoke(cli.app, ["users", "create", "--name", "Priya"])
    assert created.exit_code == 0, created.output
    user_id = created.output.strip().rsplit(" ", 1)[-1]

    result = runner.invoke(cli.app, ["link-bank", "--user", user_id], input="yes\n")
    assert result.exit_code == 0, result.output
    assert "ACH DEBIT AUTHORIZATION" in result.output
    assert "First Platypus Bank, Checking ••••6789 (available $968.60)" in result.output
    assert ACCESS_TOKEN not in result.output
    (row,) = links(engine)
    assert row.mandate_context["accepted_via"] == "cli_prompt"


@pytest.mark.parametrize("answer", ["no\n", "\n", "y\n", "YES please\n"])
def test_cli_anything_but_yes_declines(
    run_cli: tuple[CliRunner, FakePlaid, FakeStripe], engine: Engine, answer: str
) -> None:
    runner, _, stripe = run_cli
    user = create_user(engine, "Priya")
    result = runner.invoke(cli.app, ["link-bank", "--user", str(user.id)], input=answer)
    assert result.exit_code == 1
    assert "nothing was saved" in result.output
    assert links(engine) == [] and stripe.saved == []


def test_cli_accept_mandate_flag_is_recorded(
    run_cli: tuple[CliRunner, FakePlaid, FakeStripe], engine: Engine
) -> None:
    runner, plaid, _ = run_cli
    user = create_user(engine, "Priya")
    result = runner.invoke(
        cli.app,
        ["link-bank", "--user", str(user.id), "--accept-mandate", "--test-account", "no_account"],
    )
    assert result.exit_code == 0, result.output
    (row,) = links(engine)
    assert row.mandate_context["accepted_via"] == "cli_flag"
    assert row.mandate_context["test_account"] == "no_account"
    assert plaid.linked == [SandboxAccount.NO_ACCOUNT]


def test_cli_unknown_user(run_cli: tuple[CliRunner, FakePlaid, FakeStripe]) -> None:
    runner, _, _ = run_cli
    result = runner.invoke(cli.app, ["link-bank", "--user", str(uuid.uuid4())])
    assert result.exit_code == 1
    assert "no user" in result.output


def test_users_create_makes_the_wallet(engine: Engine) -> None:
    user = create_user(engine, "  Priya  ")
    assert user.name == "Priya"
    with engine.connect() as conn:
        codes = conn.execute(
            text("SELECT code FROM accounts WHERE owner_id = :id ORDER BY code"), {"id": user.id}
        ).scalars()
        assert [c.rsplit(":", 1)[-1] for c in codes] == [
            "wallet_available",
            "wallet_held",
            "wallet_pending",
        ]
    with pytest.raises(ValueError):
        create_user(engine, "   ")
