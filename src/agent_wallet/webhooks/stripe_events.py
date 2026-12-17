"""Stripe's asynchronous webhook endpoint: `POST /webhooks/stripe` (PLAN.md §7 webhook rules).

Every request goes through three steps:
1. **Verify** the `Stripe-Signature` header against `STRIPE_WEBHOOK_SECRET`, including the
   timestamp (requests older than 5 minutes are refused, so a captured request can't be
   replayed later). Anything that fails is rejected with 400 before it is parsed.
2. **Dispatch** by event type to a handler. Types we don't handle get 200 and are ignored, so
   Stripe doesn't keep retrying them.
3. **Reply:** 200 when handled (or ignored), 500 when a handler fails, so Stripe retries later.
   A wallet lock timeout (ADR-003: 5s for webhooks) is one such failure. Handlers roll back on
   failure and are idempotent, so a retry is always safe. We never retry ourselves.

Handlers are synchronous (database work) and run in a worker thread, so a handler waiting on
a wallet lock doesn't block other requests.

Logging: only the event id and type, never the payload (CLAUDE.md: no full webhook payloads).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
from typing import Any

import stripe
from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool

from agent_wallet.config import Settings
from agent_wallet.db import WalletLockTimeout
from agent_wallet.webhooks.funding import (
    FUNDING_EVENT_TYPES,
    FundingEventHandler,
    stripe_fee_lookup,
)

logger = logging.getLogger(__name__)

WEBHOOK_PATH = "/webhooks/stripe"

# Stripe's recommended tolerance. Must be passed explicitly: `verify_header` skips the
# timestamp check when tolerance is None.
SIGNATURE_TOLERANCE_SECONDS = 300

Event = Mapping[str, Any]
Handler = Callable[[Event], None]


class InvalidWebhook(Exception):
    """The request is not a genuine Stripe event. The message never contains payload data."""


def verify_event(payload: bytes, signature_header: str | None, secret: str) -> dict[str, Any]:
    """Check the signature and timestamp, then parse. Raises `InvalidWebhook` on any problem."""
    if not signature_header:
        raise InvalidWebhook("missing Stripe-Signature header")
    try:
        stripe.WebhookSignature.verify_header(
            payload, signature_header, secret, tolerance=SIGNATURE_TOLERANCE_SECONDS
        )
    except (stripe.SignatureVerificationError, ValueError):
        raise InvalidWebhook("signature verification failed") from None

    try:
        event = json.loads(payload)
    except ValueError:  # includes JSONDecodeError and UnicodeDecodeError
        raise InvalidWebhook("payload is not valid JSON") from None
    if (
        not isinstance(event, dict)
        or not isinstance(event.get("id"), str)
        or not isinstance(event.get("type"), str)
    ):
        raise InvalidWebhook("payload is not a Stripe event")
    return event


def default_handlers(settings: Settings) -> dict[str, Handler]:
    """The production handlers. Needs the Stripe key (the fee is read from Stripe)."""
    funding = FundingEventHandler(fee_lookup=stripe_fee_lookup(settings.require_stripe_key()))
    # Phase 1 handles the ACH funding events; Issuing events come in Phase 3.
    return dict.fromkeys(FUNDING_EVENT_TYPES, funding)


def dispatch(event: Event, handlers: Mapping[str, Handler]) -> bool:
    """Run the handler for this event type. Returns False if the type is not handled."""
    handler = handlers.get(event["type"])
    if handler is None:
        logger.info("stripe event %s (%s): type not handled; ignored", *_ids(event))
        return False
    handler(event)
    return True


def _ids(event: Event) -> tuple[str, str]:
    return event["id"], event["type"]


router = APIRouter()


@router.post(WEBHOOK_PATH)
async def stripe_webhook(request: Request) -> JSONResponse:
    secret: str = request.app.state.stripe_webhook_secret
    handlers: Mapping[str, Handler] = request.app.state.stripe_event_handlers

    payload = await request.body()  # raw bytes: the signature is over the exact body
    try:
        event = verify_event(payload, request.headers.get("stripe-signature"), secret)
    except InvalidWebhook as exc:
        logger.warning("rejected stripe webhook: %s", exc)
        return JSONResponse({"error": str(exc)}, status_code=400)

    try:
        handled = await run_in_threadpool(dispatch, event, handlers)
    except WalletLockTimeout:
        logger.warning("stripe event %s (%s): wallet lock timeout; Stripe will retry", *_ids(event))
        return JSONResponse({"error": "busy, retry later"}, status_code=500)
    except Exception:
        # The traceback is logged; the payload is not. The handler's transaction rolled back.
        logger.exception("stripe event %s (%s): handler failed; Stripe will retry", *_ids(event))
        return JSONResponse({"error": "handler failed"}, status_code=500)

    return JSONResponse({"received": True, "handled": handled})
