# Document Platform — stage 1–4 commands.
# Run `make help` for the overview. All targets perform real actions.
# Migrations are NEVER run automatically by `make up` (explicit operator step).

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
# tus e2e: full test stack WITHOUT host port publishing (runners occupy 80/443);
# the e2e client runs inside the api container against http://caddy.
# compose.tus.yml: disk-backed storage (host /tmp may be tmpfs -> tusd OOM).
COMPOSE_TUS := $(COMPOSE_TEST) -f deploy/compose/compose.ci.yml -f deploy/compose/compose.tus.yml
COMPOSE_TUS_RESTARTS := $(COMPOSE_TEST) -f deploy/compose/compose.tus.yml

GITLEAKS_IMAGE := zricethezav/gitleaks:v8.30.1@sha256:b109bc5f8f76a38196a3e413704fc5b9e3c32360bce4e4b603bd6f45b3721dbb

.PHONY: help install lint format-check typecheck test test-infra test-db test-fs test-storage-large test-tus test-tus-load test-tus-restarts coverage-gate frontend-build build build-worker \
        up down ps logs config-check secrets-init secrets-check storage-init clean \
        db-roles migrate db-current db-heads seed-settings bootstrap-admin check-storage

help: ## Show available commands
	@grep -E '^[a-zA-Z_-]+:.*?## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-16s\033[0m %s\n", $$1, $$2}'

install: ## Install backend (venv + locked deps) and frontend (npm ci) dependencies
	@if [ ! -d $(VENV) ]; then \
		if command -v uv >/dev/null 2>&1; then uv venv --python 3.12 --seed $(VENV); \
		else python3 -m venv $(VENV); fi; \
	fi
	$(PIP) install -r backend/requirements.lock
	cd frontend && npm ci --no-audit --no-fund

lint: ## Ruff (backend + migrations + root tests) + ESLint (frontend)
	cd backend && ../$(RUFF) check app tests migrations ../tests/infra ../tests/db ../tests/fs ../tests/tus
	cd frontend && npx eslint .

format-check: ## Ruff format check (backend + migrations + root tests)
	cd backend && ../$(RUFF) format --check app tests migrations ../tests/infra ../tests/db ../tests/fs ../tests/tus

typecheck: ## mypy strict (backend) + tsc strict (frontend)
	cd backend && ../$(MYPY)
	cd frontend && npx tsc -b --noEmit

test: ## Backend unit tests + frontend unit tests
	cd backend && ../$(PYTEST) -q
	cd frontend && npx vitest run

test-infra: ## Infrastructure tests (compose config/smoke, ports, worker, storage script, secrets) — requires Docker
	$(PYTEST) tests/infra -q

db-roles: ## Bootstrap PostgreSQL roles as DB admin (idempotent; before migrations)
	@test -f .env || cp .env.example .env
	bash deploy/scripts/db-roles.sh $(COMPOSE_DEV)

migrate: ## Run Alembic migrations as app_migrator (explicit; never part of `up`)
	$(COMPOSE_DEV) run --rm api python -m app.cli migrate

db-current: ## Show current migration revision
	$(COMPOSE_DEV) run --rm api python -m app.cli current

db-heads: ## Show migration heads (must be exactly one)
	$(COMPOSE_DEV) run --rm api python -m app.cli heads

seed-settings: ## Idempotent initial settings defaults (never resets admin changes)
	$(COMPOSE_DEV) run --rm api python -m app.cli seed-settings

bootstrap-admin: ## Create first admin (ARGS="--username X"; password: deploy/secrets/bootstrap_admin_password, chmod 600)
	@test -s deploy/secrets/bootstrap_admin_password || { echo "ERROR: create deploy/secrets/bootstrap_admin_password first (openssl rand -base64 24 > deploy/secrets/bootstrap_admin_password && chmod 600 deploy/secrets/bootstrap_admin_password)" >&2; exit 1; }
	$(COMPOSE_DEV) run --rm \
		-v $(CURDIR)/deploy/secrets/bootstrap_admin_password:/run/secrets/bootstrap_admin_password:ro \
		api python -m app.cli bootstrap-admin --password-file /run/secrets/bootstrap_admin_password $(ARGS)

check-storage: ## Verify storage directories exist and are accessible (host-side, full list, no changes)
	@root=$$(grep -E '^DP_STORAGE_ROOT=' .env 2>/dev/null | tail -1 | cut -d= -f2-); root=$${root:-/srv/document-platform}; \
	cd backend && DP_STORAGE_ROOT=$$root ../$(PY) -m app.cli check-storage

test-db: ## DB integration/migration/constraint/role/storage tests on real PG17 (test profile, self-contained)
	@test -f .env || cp .env.example .env
	@bash deploy/scripts/secrets-init.sh
	@bash deploy/scripts/prepare-storage.sh --root /tmp/dp-test-storage --no-user --uid $$(id -u) --gid $$(id -g)
	@bash deploy/scripts/prepare-storage.sh --root /var/tmp/dp-large-storage --no-user --uid $$(id -u) --gid $$(id -g)
	@# DB tests need only postgres/redis/api: skip caddy so the run never binds
	@# host 80/443 (occupied on GitHub runners). Full test profile incl. caddy
	@# is exercised by the local infra smoke test (make test-infra).
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TEST) up -d --build postgres redis api
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) bash deploy/scripts/db-roles.sh $(COMPOSE_TEST)
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TEST) run --rm api python -m app.cli migrate
	@rc=0; DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TEST) exec -T \
		-e COVERAGE_FILE=/srv/document-platform/logs/.coverage.container \
		api pytest /app/tests_db -q -p no:cacheprovider --cov=app --cov-report= || rc=$$?; \
	cp /tmp/dp-test-storage/logs/.coverage.container .coverage.container 2>/dev/null || true; \
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TEST) down -v --remove-orphans; exit $$rc

test-fs: ## Filesystem integration tests (host: rename/EXDEV/modes/recovery/symlinks)
	$(PYTEST) tests/fs -q -m "not large"

test-storage-large: ## 1 GiB streaming/RAM test (host FS layer, disk-backed /var/tmp)
	$(PYTEST) tests/fs -q -m large

define TUS_RUN
	@test -f .env || cp .env.example .env
	@bash deploy/scripts/secrets-init.sh
	@bash deploy/scripts/prepare-storage.sh --root /var/tmp/dp-tus-storage --no-user --uid $$(id -u) --gid $$(id -g)
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS) up -d --build
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) bash deploy/scripts/db-roles.sh $(COMPOSE_TUS)
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS) run --rm api python -m app.cli migrate
	@rc=0; DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS) exec -T api \
		pytest /app/tests_tus -q -p no:cacheprovider -m "$(1)" || rc=$$?; \
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS) down -v --remove-orphans; exit $$rc
endef

test-tus: ## tus e2e: real tusd+Caddy+API+PG17 (create/pause/resume/finish/terminate/expiry)
	$(call TUS_RUN,not load and not restart)

test-tus-load: ## tus load: 1–2 GiB uploads, 20 concurrent sessions, RAM profile (real tusd)
	@test -f .env || cp .env.example .env
	@bash deploy/scripts/secrets-init.sh
	@bash deploy/scripts/prepare-storage.sh --root /var/tmp/dp-tus-storage --no-user --uid $$(id -u) --gid $$(id -g)
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS) up -d --build
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) bash deploy/scripts/db-roles.sh $(COMPOSE_TUS)
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS) run --rm api python -m app.cli migrate
	@rc=0; : > /tmp/dp-tusd-mem.log; \
	( while true; do docker stats --no-stream --format '{{.MemUsage}}' document-platform-test-tusd-1 >> /tmp/dp-tusd-mem.log 2>/dev/null; sleep 2; done ) & sampler=$$!; \
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS) exec -T api \
		pytest /app/tests_tus -q -p no:cacheprovider -m load || rc=$$?; \
	kill $$sampler 2>/dev/null || true; \
	echo "tusd memory peak sample:"; sort -h /tmp/dp-tusd-mem.log 2>/dev/null | tail -1; \
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS) down -v --remove-orphans; exit $$rc

test-tus-restarts: ## tus restart resilience: real tusd/API restarts mid-upload (host-side, local only)
	@test -f .env || cp .env.example .env
	@bash deploy/scripts/secrets-init.sh
	@test -s deploy/secrets/bootstrap_admin_password || (umask 077; openssl rand -base64 24 > deploy/secrets/bootstrap_admin_password)
	@bash deploy/scripts/prepare-storage.sh --root /var/tmp/dp-tus-storage --no-user --uid $$(id -u) --gid $$(id -g)
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS_RESTARTS) up -d --build
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) bash deploy/scripts/db-roles.sh $(COMPOSE_TUS_RESTARTS)
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS_RESTARTS) run --rm api python -m app.cli migrate
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS_RESTARTS) run --rm \
		-v $(CURDIR)/deploy/secrets/bootstrap_admin_password:/run/secrets/bootstrap_admin_password:ro \
		api python -m app.cli bootstrap-admin --username admin --password-file /run/secrets/bootstrap_admin_password
	@# Test/dev profile only (D-017): clamd arrives at stage 20f.
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS_RESTARTS) exec -T api env PYTHONPATH=/app python /app/tests_tus/set_clamav_off.py
	@rc=0; token=$$(DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS_RESTARTS) exec -T api \
		python -m app.cli mint-access-token --username admin --ttl-minutes 60); \
	DP_TUS_E2E_TOKEN=$$token DP_TUS_E2E_BASE_URL=http://localhost $(PYTEST) tests/tus -q -m restart || rc=$$?; \
	DP_API_UID=$$(id -u) DP_API_GID=$$(id -g) $(COMPOSE_TUS_RESTARTS) down -v --remove-orphans; exit $$rc

# coverage-gate tools: project venv locally; CI installs deps with system pip
# (no backend/.venv on the runner) — fall back to tools on PATH.
COV_PYTEST := $(if $(wildcard $(VENV)/bin/pytest),../$(VENV)/bin/pytest,pytest)
COVERAGE := $(if $(wildcard $(VENV)/bin/coverage),$(VENV)/bin/coverage,coverage)

coverage-gate: ## Coverage gates (TESTING.md §3): host unit + container DB data combined
	cd backend && COVERAGE_FILE=../.coverage.host $(COV_PYTEST) -q --cov=app --cov-report=
	$(COVERAGE) combine --keep .coverage.host .coverage.container
	@# report implicitly re-combines .coverage.* parallel files; --keep-combined
	@# preserves the host/container inputs so the gate is re-runnable.
	$(COVERAGE) report --keep-combined --include='backend/app/storage/*' --fail-under=85
	$(COVERAGE) report --keep-combined --include='backend/app/*' --fail-under=80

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
	docker run --rm -v "$(CURDIR):/repo:ro" $(GITLEAKS_IMAGE) detect --source=/repo --config=/repo/.gitleaks.toml --no-banner --redact --exit-code=1

storage-init: ## Prepare /srv/document-platform (REQUIRES SUDO, explicit run)
	sudo bash deploy/scripts/prepare-storage.sh

clean: ## Remove build artifacts and caches (does NOT touch data or secrets)
	rm -rf frontend/dist frontend/node_modules/.tmp backend/.mypy_cache backend/.ruff_cache backend/.pytest_cache
	find backend -type d -name __pycache__ -prune -exec rm -rf {} +
