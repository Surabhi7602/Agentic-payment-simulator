"""FastAPI app wiring. Run with `make serve` (uvicorn, factory mode).

`create_app()` loads settings first, so the sandbox guards run before the server accepts a
request. It refuses to start without `STRIPE_WEBHOOK_SECRET` (an endpoint that can't verify
signatures must not exist) or without `STRIPE_SECRET_KEY` (needed to read ACH fees).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping

from fastapi import FastAPI

from agent_wallet.config import Settings, get_settings
from agent_wallet.webhooks import stripe_events


def create_app(
    *,
    settings: Settings | None = None,
    stripe_event_handlers: Mapping[str, stripe_events.Handler] | None = None,
) -> FastAPI:
    settings = settings if settings is not None else get_settings()
    webhook_secret = settings.require_stripe_webhook_secret()  # ConfigError if missing

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    # No interactive docs: this server only exists for Stripe to call.
    app = FastAPI(title="agent-wallet", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.stripe_webhook_secret = webhook_secret
    app.state.stripe_event_handlers = dict(
        stripe_event_handlers
        if stripe_event_handlers is not None
        else stripe_events.default_handlers(settings)  # ConfigError without STRIPE_SECRET_KEY
    )
    app.include_router(stripe_events.router)

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    return app
