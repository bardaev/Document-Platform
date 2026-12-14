# Document Platform

Персональная платформа конвертации документов: Modular Monolith (FastAPI) +
изолированные Worker-конвертеры (плагины), PostgreSQL — источник истины,
Caddy — единственная публичная точка входа. Полная архитектура и требования —
в комплекте документов корневого каталога ([PROJECT.md](PROJECT.md),
[ARCHITECTURE.md](ARCHITECTURE.md), [DECISIONS.md](DECISIONS.md)).

**Текущий статус: этап 1 «Репозиторий и инфраструктура» реализован**
(каркас backend/frontend, Worker-образ с инструментами, compose dev/test,
Caddy, секреты, скрипт каталогов, Makefile, CI, infra-тесты).
Бизнес-функции (БД, загрузки, задачи, конвертации, UI-страницы) — последующие
этапы по [IMPLEMENTATION_PLAN.md](IMPLEMENTATION_PLAN.md); в каркасе они
намеренно отсутствуют.

## Структура

```
backend/            FastAPI-каркас (app/core, app/gateway), тесты, Dockerfile API
backend/workers/    Worker-образ: Dockerfile, самопроверка инструментов, манифест версий
frontend/           Vite + React + TypeScript (strict) + MUI v7 / MD3-токены
deploy/             compose (dev/test), Caddyfile, скрипты, секреты (gitignored)
tests/infra/        инфраструктурные тесты этапа 1 (реальные Docker/compose/скрипты)
.github/workflows/  CI этапа 1
*.md                проектная документация (этап 0)
```

## Требования

- Linux x86_64, cgroups v2, Docker Engine ≥ 24 + Compose v2
- Python 3.12+ (локально; в образе — 3.12), Node 24, npm
- `make`, `openssl`, `git`; для системной подготовки каталогов — `sudo`

## Быстрый старт (dev)

```bash
make install        # venv backend + locked deps; npm ci frontend
make secrets-init   # ЛОКАЛЬНЫЕ dev-секреты в deploy/secrets (chmod 600, не коммитятся)
cp .env.example .env

# Каталоги хранения (системный путь, требует sudo; идемпотентно, dry-run доступен):
make storage-init
# Без sudo для локальной разработки можно использовать временный корень:
#   bash deploy/scripts/prepare-storage.sh --root /tmp/dp-dev-storage --no-user \
#        --uid "$(id -u)" --gid "$(id -g)"
#   затем запускать make up с DP_STORAGE_ROOT=/tmp/dp-dev-storage

make build          # frontend/dist + образ api + образ worker
make up             # dev-стек: caddy/api/postgres/redis (только 80/443 наружу)
```

Проверка:

```bash
curl -s http://localhost/            # SPA (этап 1: стартовая страница каркаса)
curl -sk https://localhost/          # TLS internal CA, без HSTS (dev/LAN)
curl -s http://localhost/healthz     # 404 — внутренние эндпоинты не маршрутизируются
make ps                              # все сервисы healthy
make config-check                    # валидация .env/секретов/dist/compose
```

Остановка: `make down`. Логи: `make logs`.

## Проверки и тесты

```bash
make lint           # ruff + eslint
make format-check   # ruff format --check
make typecheck      # mypy strict + tsc strict
make test           # unit: backend (pytest) + frontend (vitest)
make test-infra     # infra: compose config/smoke, изоляция портов, worker-образ,
                    # скрипт каталогов, секреты/gitleaks (требует Docker и make build)
make secrets-check  # gitleaks-скан репозитория (пиннингованный образ)
```

CI (GitHub Actions, `.github/workflows/ci.yml`): ruff lint/format, mypy, eslint,
tsc, unit-тесты, production-сборка frontend, валидация compose, тесты скрипта
каталогов/топологии/секретов, gitleaks. Integration/contract/migration/golden/
E2E/load-пайплайны появятся на своих этапах (не имитируются).

## Секреты и безопасность

- Реальные секреты — только в `deploy/secrets/` (gitignored, chmod 600);
  в репозитории — `.env.example` и `*.example` placeholders.
- Наружу публикуются только порты Caddy 80/443; PostgreSQL/Redis/api — во
  внутренней сети без egress (`internal: true`).
- Worker: uid 10001, без Docker socket, совместим с `no-new-privileges` +
  `cap_drop ALL` и `--network none`.
- HSTS включается только в public-режиме (этап 22, `deploy/Caddyfile.public.example`);
  dev/LAN — без HSTS (D-031).
- Образы пиннятся по digest; зависимости — lock-файлы
  (`backend/requirements.lock`, `frontend/package-lock.json`); версии инструментов
  Worker — `backend/workers/tools-manifest.expected.json`.

## Документация

Точка входа — [PROJECT.md](PROJECT.md) (§9 — карта документов). Развёртывание —
[DEPLOYMENT.md](DEPLOYMENT.md), тестирование — [TESTING.md](TESTING.md),
решения — [DECISIONS.md](DECISIONS.md), история изменений — [CHANGELOG.md](CHANGELOG.md).
Правила работы (в т.ч. для AI-агентов) — [AGENTS.md](AGENTS.md).