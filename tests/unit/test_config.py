"""The sandbox-only guards in config.py (PLAN.md §5)."""

from __future__ import annotations

from pathlib import Path

import pytest

from agent_wallet.config import ConfigError, Settings, load_settings

ENV_VARS = [
    "DATABASE_URL",
    "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "STRIPE_ISSUING_AUTH_SECRET",
    "PLAID_CLIENT_ID",
    "PLAID_SECRET",
    "PLAID_ENV",
]


@pytest.fixture(autouse=True)
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Isolate each test from the developer's real environment and .env file."""
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.chdir(tmp_path)  # no .env here


def test_defaults_need_no_keys() -> None:
    settings = Settings()
    assert settings.stripe_secret_key is None
    assert settings.plaid_env == "sandbox"


def test_accepts_stripe_test_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_abc123")
    assert Settings().require_stripe_key() == "sk_test_abc123"


@pytest.mark.parametrize("key", ["sk_live_abc123", "rk_live_abc123", "rk_test_abc123", "abc"])
def test_refuses_non_test_stripe_key(monkeypatch: pytest.MonkeyPatch, key: str) -> None:
    monkeypatch.setenv("STRIPE_SECRET_KEY", key)
    with pytest.raises(ConfigError) as exc:
        load_settings()
    assert "STRIPE_SECRET_KEY" in str(exc.value)
    assert key not in str(exc.value), "the refused key must never appear in the error"


@pytest.mark.parametrize("env", ["production", "development", "Sandbox", ""])
def test_refuses_non_sandbox_plaid(monkeypatch: pytest.MonkeyPatch, env: str) -> None:
    monkeypatch.setenv("PLAID_ENV", env)
    with pytest.raises(ConfigError, match="PLAID_ENV"):
        load_settings()


def test_blank_key_counts_as_unset(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRIPE_SECRET_KEY", "")
    with pytest.raises(ConfigError, match="not set"):
        Settings().require_stripe_key()


def test_secrets_are_not_shown_when_printed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_supersecret")
    monkeypatch.setenv("PLAID_SECRET", "plaid-supersecret")
    shown = repr(Settings()) + str(Settings())
    assert "supersecret" not in shown


def test_missing_plaid_credentials_fail_clearly() -> None:
    with pytest.raises(ConfigError, match="PLAID_CLIENT_ID"):
        Settings().require_plaid()
