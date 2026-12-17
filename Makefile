# More targets (demo, recon) are added as their phases land (PLAN.md §12).

TEST_DATABASE_URL ?= postgresql+psycopg://wallet:wallet@localhost:5432/wallet_test

# Events `make listen` forwards. Phase 1: ACH funding. Issuing events are added in Phase 3.
STRIPE_EVENTS = payment_intent.processing,payment_intent.succeeded,payment_intent.payment_failed

.PHONY: help install up down reset-db migrate serve listen test test-integration lint format typecheck check

help:
	@echo "install    install Python 3.12 + dependencies with uv"
	@echo "up         start Postgres (Docker) and wait until it is ready"
	@echo "down       stop Postgres (data is kept)"
	@echo "reset-db   stop Postgres and DELETE all local data"
	@echo "migrate    apply migrations to the dev database"
	@echo "serve      run the webhook server on localhost:8000 (needs STRIPE_WEBHOOK_SECRET)"
	@echo "listen     forward Stripe sandbox events to the local server (Stripe CLI)"
	@echo "test       run tests (migrates the test database first)"
	@echo "test-integration  run tests that call the real Plaid/Stripe sandboxes"
	@echo "lint       ruff lint + format check"
	@echo "format     auto-format with ruff"
	@echo "typecheck  mypy (strict)"
	@echo "check      lint + typecheck + test"

install:
	uv sync

up:
	docker compose up -d --wait postgres

down:
	docker compose down

reset-db:
	docker compose down -v

migrate:
	uv run alembic upgrade head

serve:
	uv run uvicorn agent_wallet.api:create_app --factory --host 127.0.0.1 --port 8000 --reload --reload-dir src

listen:
	stripe listen --events $(STRIPE_EVENTS) --forward-to localhost:8000/webhooks/stripe

test:
	uv run alembic -x db_url=$(TEST_DATABASE_URL) upgrade head
	TEST_DATABASE_URL=$(TEST_DATABASE_URL) uv run pytest

test-integration:
	uv run alembic -x db_url=$(TEST_DATABASE_URL) upgrade head
	TEST_DATABASE_URL=$(TEST_DATABASE_URL) uv run pytest -m integration

lint:
	uv run ruff check .
	uv run ruff format --check .

format:
	uv run ruff format .
	uv run ruff check --fix .

typecheck:
	uv run mypy

check: lint typecheck test
