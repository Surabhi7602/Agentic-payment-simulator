"""Command-line interface. Commands are added phase by phase (PLAN.md §12)."""

from __future__ import annotations

import typer
from sqlalchemy import text

from agent_wallet.config import ConfigError, get_settings
from agent_wallet.db import get_engine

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


if __name__ == "__main__":
    app()
