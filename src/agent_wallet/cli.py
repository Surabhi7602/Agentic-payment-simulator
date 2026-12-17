"""Command-line interface. Commands are added phase by phase (PLAN.md §12)."""

from __future__ import annotations

import uuid
from typing import Annotated, NoReturn

import stripe
import typer
from sqlalchemy import text

from agent_wallet.bank_links import LinkBankError, link_bank
from agent_wallet.config import ConfigError, get_settings
from agent_wallet.db import get_engine
from agent_wallet.money import money
from agent_wallet.rails.plaid_client import PlaidClient, PlaidError, SandboxAccount
from agent_wallet.rails.stripe_ach import BankSetupFailed, StripeACHClient
from agent_wallet.users import create_user

app = typer.Typer(help="agent-wallet: a card for an AI agent (sandbox only).", no_args_is_help=True)


@app.callback()
def main() -> None:
    """Every command loads settings first, so the sandbox guards run before anything else."""
    try:
        get_settings()
    except ConfigError as exc:
        typer.secho(str(exc), fg=typer.colors.RED, err=True)
        raise typer.Exit(code=2) from None


@app.command()
def doctor() -> None:
    """Check configuration and the database connection."""
    settings = get_settings()
    typer.echo(f"Stripe key:   {'set (test mode)' if settings.stripe_secret_key else 'not set'}")
    typer.echo(
        f"Plaid:        {'set' if settings.plaid_secret else 'not set'} ({settings.plaid_env})"
    )
    try:
        with get_engine().connect() as conn:
            version = conn.execute(text("SELECT version_num FROM alembic_version")).scalar()
        typer.echo(f"Database:     connected, migration {version}")
    except Exception as exc:  # report, don't crash: this is a diagnostic command
        typer.secho(f"Database:     not reachable ({type(exc).__name__})", fg=typer.colors.RED)
        raise typer.Exit(code=1) from None


users_app = typer.Typer(help="Manage users (the humans who own wallets).", no_args_is_help=True)
app.add_typer(users_app, name="users")


@users_app.command("create")
def users_create(name: Annotated[str, typer.Option("--name", help="The user's name.")]) -> None:
    """Create a user and their wallet accounts."""
    try:
        user = create_user(get_engine(), name)
    except ValueError as exc:
        _fail(str(exc))
    typer.echo(f"Created user {user.name}: {user.id}")


# Factories, so tests can substitute fakes for the real sandbox clients.
def _plaid_client() -> PlaidClient:
    return PlaidClient(*get_settings().require_plaid())


def _stripe_ach() -> StripeACHClient:
    return StripeACHClient(get_settings().require_stripe_key())


def _fail(message: str) -> NoReturn:
    typer.secho(message, fg=typer.colors.RED, err=True)
    raise typer.Exit(code=1)


@app.command("link-bank")
def link_bank_command(
    user: Annotated[uuid.UUID, typer.Option("--user", help="The user's id.")],
    accept_mandate: Annotated[
        bool,
        typer.Option(
            "--accept-mandate",
            help="Accept the ACH authorization without the prompt (for scripts). Recorded as such.",
        ),
    ] = False,
    test_account: Annotated[
        SandboxAccount,
        typer.Option(
            "--test-account",
            help="Which Stripe test bank account to link: decides whether debits succeed or fail.",
        ),
    ] = SandboxAccount.SUCCESS,
) -> None:
    """Link a Sandbox bank account (Plaid) to Stripe and record the ACH mandate."""

    def confirm(mandate: str) -> bool:
        typer.echo("\n" + mandate + "\n")
        if accept_mandate:
            typer.echo("Accepted with --accept-mandate.")
            return True
        answer: str = typer.prompt('Type "yes" to accept', default="", show_default=False)
        return answer.strip() == "yes"

    try:
        link = link_bank(
            engine=get_engine(),
            user_id=user,
            plaid=_plaid_client(),
            stripe_ach=_stripe_ach(),
            confirm_mandate=confirm,
            accepted_via="cli_flag" if accept_mandate else "cli_prompt",
            test_account=test_account,
        )
    except (LinkBankError, PlaidError, BankSetupFailed, ConfigError) as exc:
        _fail(str(exc))
    except stripe.StripeError as exc:
        _fail(f"Stripe: {exc.user_message or type(exc).__name__}")

    balance = money(link.available_minor) if link.available_minor is not None else "unknown"
    typer.echo(
        f"Linked {link.institution_name}, {link.account_name} ••••{link.mask}"
        f" (available {balance})."
    )
    typer.echo(f"Mandate recorded. Bank link {link.id} is ready for `agent-wallet fund`.")


if __name__ == "__main__":
    app()
