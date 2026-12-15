"""Settings loaded from the environment / .env, with sandbox-only safety guards.

The guards (PLAN.md §5) refuse to run with anything that could move real money:
- a Stripe key that is not a secret *test* key (`sk_test_...`);
- a Plaid environment other than `sandbox`.

Stripe and Plaid credentials are optional so that the ledger, migrations and tests can run
before any sandbox account exists. Code that talks to Stripe or Plaid asks for them with
`require_stripe_key()` / `require_plaid()`, which fail clearly if they are missing.

Secrets are held as `SecretStr`, so printing or logging the settings never shows them.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

STRIPE_TEST_KEY_PREFIX = "sk_test_"
PLAID_SANDBOX = "sandbox"


class ConfigError(RuntimeError):
    """Configuration is missing or unsafe; the app must not start."""


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    database_url: str = "postgresql+psycopg://wallet:wallet@localhost:5432/wallet"

    stripe_secret_key: SecretStr | None = None
    stripe_webhook_secret: SecretStr | None = None
    stripe_issuing_auth_secret: SecretStr | None = None

    plaid_client_id: str | None = None
    plaid_secret: SecretStr | None = None
    plaid_env: str = PLAID_SANDBOX

    ollama_host: str = "http://localhost:11434"
    ollama_model: str = "qwen2.5:7b"

    @field_validator(
        "stripe_secret_key",
        "stripe_webhook_secret",
        "stripe_issuing_auth_secret",
        "plaid_secret",
        "plaid_client_id",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, value: object) -> object:
        # An empty line like `STRIPE_SECRET_KEY=` in .env means "not set".
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("stripe_secret_key")
    @classmethod
    def _stripe_key_must_be_test(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not value.get_secret_value().startswith(STRIPE_TEST_KEY_PREFIX):
            # Never echo the key itself, not even part of it.
            raise ValueError(
                f"STRIPE_SECRET_KEY must be a Stripe test-mode secret key "
                f"(starting with '{STRIPE_TEST_KEY_PREFIX}'). Live and restricted keys are refused."
            )
        return value

    @field_validator("plaid_env")
    @classmethod
    def _plaid_must_be_sandbox(cls, value: str) -> str:
        if value != PLAID_SANDBOX:
            raise ValueError(f"PLAID_ENV must be '{PLAID_SANDBOX}', got {value!r}.")
        return value

    def require_stripe_key(self) -> str:
        if self.stripe_secret_key is None:
            raise ConfigError("STRIPE_SECRET_KEY is not set. Add your sk_test_ key to .env.")
        return self.stripe_secret_key.get_secret_value()

    def require_stripe_webhook_secret(self) -> str:
        if self.stripe_webhook_secret is None:
            raise ConfigError(
                "STRIPE_WEBHOOK_SECRET is not set. Run `make listen` and copy the whsec_ value."
            )
        return self.stripe_webhook_secret.get_secret_value()

    def require_plaid(self) -> tuple[str, str]:
        if self.plaid_client_id is None or self.plaid_secret is None:
            raise ConfigError("PLAID_CLIENT_ID and PLAID_SECRET must be set in .env.")
        return self.plaid_client_id, self.plaid_secret.get_secret_value()


def load_settings() -> Settings:
    """Build settings, turning validation errors into a ConfigError without leaking values."""
    from pydantic import ValidationError

    try:
        return Settings()
    except ValidationError as exc:
        messages = "; ".join(
            f"{'.'.join(str(p) for p in err['loc']).upper()}: {err['msg']}" for err in exc.errors()
        )
        raise ConfigError(f"Refusing to start: {messages}") from None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return load_settings()
