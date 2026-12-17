"""The Stripe webhook endpoint: signature checks, dispatch and status codes (PLAN.md §7).

Payloads are signed here the way Stripe signs them (HMAC-SHA256 over "<timestamp>.<body>"),
so these tests need no network and no Stripe account.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Callable
from typing import Any

import pytest
from fastapi.testclient import TestClient

from agent_wallet.api import create_app
from agent_wallet.config import ConfigError, Settings
from agent_wallet.db import WalletLockTimeout
from agent_wallet.webhooks.funding import FUNDING_EVENT_TYPES
from agent_wallet.webhooks.stripe_events import WEBHOOK_PATH, Event, default_handlers

SECRET = "whsec_test_secret_for_unit_tests"
SENTINEL = "do-not-log-this-payload-value"


def sign(payload: bytes, secret: str = SECRET, timestamp: int | None = None) -> str:
    t = int(time.time()) if timestamp is None else timestamp
    digest = hmac.new(secret.encode(), f"{t}.".encode() + payload, hashlib.sha256).hexdigest()
    return f"t={t},v1={digest}"


def event_body(event_type: str = "payment_intent.succeeded", event_id: str = "evt_1") -> bytes:
    return json.dumps(
        {
            "id": event_id,
            "type": event_type,
            "data": {"object": {"id": "pi_123", "description": SENTINEL}},
        }
    ).encode()


def make_client(handlers: dict[str, Callable[[Event], None]]) -> TestClient:
    settings = Settings(_env_file=None, stripe_webhook_secret=SECRET)  # type: ignore[call-arg]
    return TestClient(create_app(settings=settings, stripe_event_handlers=handlers))


@pytest.fixture
def calls() -> list[Event]:
    return []


@pytest.fixture
def client(calls: list[Event]) -> TestClient:
    return make_client({"payment_intent.succeeded": calls.append})


def post(client: TestClient, body: bytes, signature: str | None) -> Any:
    headers = {"Content-Type": "application/json"}
    if signature is not None:
        headers["Stripe-Signature"] = signature
    return client.post(WEBHOOK_PATH, content=body, headers=headers)


# --- accepted -------------------------------------------------------------------------------


def test_valid_event_is_dispatched_once(client: TestClient, calls: list[Event]) -> None:
    body = event_body()
    response = post(client, body, sign(body))
    assert response.status_code == 200
    assert response.json() == {"received": True, "handled": True}
    assert len(calls) == 1
    assert calls[0]["id"] == "evt_1"


def test_unhandled_type_gets_200_and_is_ignored(client: TestClient, calls: list[Event]) -> None:
    body = event_body("customer.created")
    response = post(client, body, sign(body))
    assert response.status_code == 200
    assert response.json() == {"received": True, "handled": False}
    assert calls == []


def test_recent_timestamp_within_tolerance_is_accepted(client: TestClient) -> None:
    body = event_body()
    assert post(client, body, sign(body, timestamp=int(time.time()) - 60)).status_code == 200


# --- rejected before parsing (400) ----------------------------------------------------------


@pytest.mark.parametrize(
    "signature",
    [
        None,  # header missing
        "",  # header empty
        "garbage",  # not a Stripe signature header
        "WRONG_SECRET",  # signed with another secret
        "OLD",  # outside the 5-minute tolerance (replayed request)
    ],
)
def test_bad_signature_is_rejected(
    client: TestClient, calls: list[Event], signature: str | None
) -> None:
    body = event_body()
    if signature == "WRONG_SECRET":
        signature = sign(body, secret="whsec_someone_else")
    elif signature == "OLD":
        signature = sign(body, timestamp=int(time.time()) - 600)
    response = post(client, body, signature)
    assert response.status_code == 400
    assert calls == []


def test_tampered_body_is_rejected(client: TestClient, calls: list[Event]) -> None:
    signed = event_body(event_id="evt_original")
    tampered = event_body(event_id="evt_forged")
    assert post(client, tampered, sign(signed)).status_code == 400
    assert calls == []


@pytest.mark.parametrize("body", [b"not json", b"[1, 2]", b'{"id": "evt_1"}', b"\xff\xfe"])
def test_signed_but_not_an_event_is_rejected(
    client: TestClient, calls: list[Event], body: bytes
) -> None:
    assert post(client, body, sign(body)).status_code == 400
    assert calls == []


# --- handler failures (500, so Stripe retries) ----------------------------------------------


def _raise(exc: Exception) -> Callable[[Event], None]:
    def handler(event: Event) -> None:
        raise exc

    return handler


def test_wallet_lock_timeout_returns_500() -> None:
    client = make_client({"payment_intent.succeeded": _raise(WalletLockTimeout("busy"))})
    body = event_body()
    response = post(client, body, sign(body))
    assert response.status_code == 500
    assert SENTINEL not in response.text


def test_unexpected_handler_error_returns_500() -> None:
    client = make_client({"payment_intent.succeeded": _raise(RuntimeError("boom"))})
    body = event_body()
    response = post(client, body, sign(body))
    assert response.status_code == 500
    assert "boom" not in response.text


# --- logging and startup ----------------------------------------------------------------------


@pytest.mark.parametrize("valid", [True, False])
def test_payload_is_never_logged(
    client: TestClient, caplog: pytest.LogCaptureFixture, valid: bool
) -> None:
    body = event_body()
    with caplog.at_level("DEBUG"):
        post(client, body, sign(body) if valid else "garbage")
    assert caplog.records, "expected the endpoint to log something"
    assert SENTINEL not in caplog.text


def test_failing_handler_logs_ids_not_payload(caplog: pytest.LogCaptureFixture) -> None:
    client = make_client({"payment_intent.succeeded": _raise(RuntimeError("boom"))})
    body = event_body()
    with caplog.at_level("INFO"):
        post(client, body, sign(body))
    assert "evt_1" in caplog.text
    assert SENTINEL not in caplog.text


def test_refuses_to_start_without_webhook_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STRIPE_WEBHOOK_SECRET", raising=False)
    with pytest.raises(ConfigError, match="STRIPE_WEBHOOK_SECRET"):
        create_app(settings=Settings(_env_file=None))  # type: ignore[call-arg]


def test_refuses_to_start_without_stripe_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    settings = Settings(_env_file=None, stripe_webhook_secret=SECRET)  # type: ignore[call-arg]
    with pytest.raises(ConfigError, match="STRIPE_SECRET_KEY"):
        create_app(settings=settings)


def test_funding_events_are_registered() -> None:
    settings = Settings(_env_file=None, stripe_secret_key="sk_test_unit")  # type: ignore[call-arg]
    handlers = default_handlers(settings)
    assert set(FUNDING_EVENT_TYPES) == {
        "payment_intent.processing",
        "payment_intent.succeeded",
        "payment_intent.payment_failed",
    }
    assert set(FUNDING_EVENT_TYPES) <= handlers.keys()


def test_healthz(client: TestClient) -> None:
    assert client.get("/healthz").json() == {"status": "ok"}
