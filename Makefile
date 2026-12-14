# Document Platform — stage 1 infrastructure commands.
# Run `make help` for the overview. All targets perform real actions.

SHELL := /bin/bash
.DEFAULT_GOAL := help

VENV := backend/.venv
PY := $(VENV)/bin/python
PIP := $(VENV)/bin/pip
PYTEST := $(VENV)/bin/pytest
RUFF := $(VENV)/bin/ruff
MYPY := $(VENV)/bin/mypy

COMPOSE_BASE := docker compose --env-file .env -f deploy/compose/compose.yml
COMPOSE_DEV := $(COMPOSE_BASE) -f deploy/compose/compose.dev.yml
COMPOSE_TEST := docker compose --env-file .env -f deploy/compose/compose.yml -f deploy/compose/compose.test.yml

GITLEAKS_IMAGE := zricethezav/gitleaks:v8.30.1@sha256:b109bc5f8f76a38196a3e413704fc5b9e3c32360bce4e4b603bd6f45b3721dbb

.PHONY: help install lint format-check typecheck test test-infra frontend-build build build-worker \
        up down ps logs config-check secrets-init secrets-check storage-init clean

help: ## Show available commands
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

install: ## Install backend (venv + locked deps) and frontend (npm ci) dependencies
	@if [ ! -d $(VENV) ]; then \
		if command -v uv >/dev/null 2>&1; then uv venv --python 3.12 --seed $(VENV); \
		else python3 -m venv $(VENV); fi; \
	fi
	$(PIP) install -r backend/requirements.lock
	cd frontend && npm ci --no-audit --no-fund

lint: ## Ruff (backend) + ESLint (frontend)
	cd backend && ../$(RUFF) check app tests
	cd frontend && npx eslint .

format-check: ## Ruff format check (backend)
	cd backend && ../$(RUFF) format --check app tests

typecheck: ## mypy strict (backend) + tsc strict (frontend)
	cd backend && ../$(MYPY)
	cd frontend && npx tsc -b --noEmit

test: ## Backend unit tests + frontend unit tests
	cd backend && ../$(PYTEST) -q
	cd frontend && npx vitest run

test-infra: ## Infrastructure tests (compose config/smoke, ports, worker, storage script, secrets) — requires Docker
	$(PYTEST) tests/infra -q

frontend-build: ## Build frontend production bundle (frontend/dist)
	cd frontend && npm run build

build: frontend-build ## Build frontend bundle + api image + worker image
	$(COMPOSE_DEV) build api
	docker build -t document-platform/worker:0.1.0 -f backend/workers/Dockerfile backend/workers

build-worker: ## Build only the worker tooling image
	docker build -t document-platform/worker:0.1.0 -f backend/workers/Dockerfile backend/workers

up: config-check ## Start the dev stack (detached)
	$(COMPOSE_DEV) up -d

down: ## Stop the dev stack
	$(COMPOSE_DEV) down

ps: ## Show dev stack status
	$(COMPOSE_DEV) ps

logs: ## Tail dev stack logs
	$(COMPOSE_DEV) logs -f --tail=100

config-check: ## Validate .env/secrets/dist and compose configuration (dev + test profiles)
	bash deploy/scripts/check-env.sh
	$(COMPOSE_DEV) config -q
	$(COMPOSE_TEST) config -q

secrets-init: ## Generate LOCAL DEV secrets in deploy/secrets (idempotent, chmod 600)
	bash deploy/scripts/secrets-init.sh

secrets-check: ## Scan the repository for leaked secrets (gitleaks, pinned image)
	docker run --rm -v "$(CURDIR):/repo:ro" $(GITLEAKS_IMAGE) detect --source=/repo --no-banner --redact --exit-code=1

storage-init: ## Prepare /srv/document-platform (REQUIRES SUDO, explicit run)
	sudo bash deploy/scripts/prepare-storage.sh

clean: ## Remove build artifacts and caches (does NOT touch data or secrets)
	rm -rf frontend/dist frontend/node_modules/.tmp backend/.mypy_cache backend/.ruff_cache backend/.pytest_cache
	find backend -type d -name __pycache__ -prune -exec rm -rf {} +
