# TESTING.md — Стратегия тестирования

Версия: 1.0 (ЭТАП 0). Принципы: Quality-first, Reliability-first. Тесты добавляются вместе с реализацией (AGENTS.md); поддержка форматов не заявляется без golden-тестов.

---

## 1. Пирамида и инструменты

| Уровень | Инструменты | Что покрывает |
|---------|-------------|---------------|
| Unit (backend) | pytest | сервисы модулей, state machine, admission/scheduler-логика, QA-пороги, сигнатуры, утилиты |
| Unit (frontend) | Vitest + Testing Library + MSW (dev) | компоненты, hooks, stores, error mapping, токены/контраст |
| Integration | pytest + compose test-profile (реальные PostgreSQL/Redis/FS) | транзакции+outbox, tus hooks, leases, relay, API+БД, worker sandbox |
| Contract | pytest по OpenAPI | схема ответов, error envelope, пагинация, authz-матрица, IDOR-негативы |
| Golden | pytest + корпус фикстур | каждая заявленная пара конвертации, QA-метрики, регрессия качества |
| E2E | Playwright (+ @axe-core/playwright) | критические пользовательские потоки, a11y, визуальные снапшоты |
| Load | locust (dev, D-025) | адаптивный бюджет, очереди, большие файлы, стабильность |
| Security | pytest + скрипты + pip-audit/npm audit | чеклист SECURITY.md §19, sandbox-нарушения, бомбы |
| Chaos/Recovery | pytest + compose-сценарии | RECOVERY.md §9 |

Инфраструктурные дополнения dev-цепочки (ruff, mypy, pip-audit, npm audit, locust, msw, axe) обоснованы в DECISIONS.md D-025; новых обязательных runtime-технологий не вводится.

## 2. Окружения

- **test-profile compose** (D-037): отдельные контейнеры postgres/redis/api/workers с тестовыми лимитами, tmp-том `/tmp/dp-test-storage`; без testcontainers — единый compose-механизм с production (меньше расхождений).
- Фикстуры: фабрики пользователей/файлов/задач; очистка транзакциями/усечением таблиц между тестами; FS-изолированный корень на тест-сессию.
- CI-сервисы: те же образы, что production (пиннинг); переменные — тестовые секреты.
- Локальный запуск: `make test` (unit), `make test-integration` (compose up test-profile), `make test-e2e`, `make test-load`.

### 2.1 Фактические команды этапа 1 (реализовано 2026-12-14)

| Команда | Что выполняет |
|---------|---------------|
| `make lint` | ruff check (backend) + eslint (frontend) |
| `make format-check` | ruff format --check |
| `make typecheck` | mypy strict (app/) + tsc -b --noEmit (strict) |
| `make test` | pytest backend/tests (28 тестов: health/config/request_id/logging/errors/telemetry/startup) + vitest frontend (9 тестов: MD3-токены/контраст, StartPage, routing) |
| `make test-infra` | pytest tests/infra — реальные проверки: валидность compose (dev/test), топология/изоляция портов/отсутствие socket/privileged, smoke compose test-profile (запуск, healthchecks всех сервисов, SPA http/https без HSTS, 404 внутренних эндпоинтов снаружи, envelope через /api/*, internal readyz, порты 5432/6379 закрыты, publishers только у caddy), Worker-образ (uid 10001, манифест инструментов, hardened+network none), скрипт каталогов (tmp: создание/права/идемпотентность/dry-run/конфликты), гигиена секретов (.gitignore, tracked-файлы, gitleaks) |
| `make secrets-check` | gitleaks-скан репозитория (пиннингованный образ v8.30.1) |
| `make config-check` | check-env.sh + `docker compose config -q` обоих профилей |

Smoke/worker-тесты требуют Docker и предварительного `make build`; при отсутствии предпосылок пропускаются с явной причиной (не отмечаются как пройденные). Integration/contract/migration/golden/E2E/load-пайплайны — на своих этапах; в CI этапа 1 не имитируются.

### 2.2 Фактические команды этапа 2 (реализовано 2026-12-21)

| Команда | Что выполняет |
|---------|---------------|
| `make test` | unit backend (73 теста: + metadata/типы/defaults, DB-config/секреты, Argon2id, seed-значения, storage-check, CLI-валидация; health-тесты этапа 1 обновлены под реальные PG/FS-проверки) + frontend vitest |
| `make test-db` | self-contained прогон на реальном PG17: test-стек → db-roles → migrate → `tests/db` внутри api-контейнера (32 теста: migrations/constraints/roles/seed/bootstrap/cycle) → down -v |
| `make db-roles` / `make migrate` / `make db-current` / `make db-heads` | bootstrap ролей / миграции как app_migrator / ревизия / heads |
| `make seed-settings` / `make bootstrap-admin ARGS=...` / `make check-storage` | идемпотентные defaults / первый admin / проверка каталогов |

CI job `database` выполняет `make test-db` на ubuntu-runner (Docker доступен); lint покрывает `migrations/` и `tests/db`.

### 2.3 Фактические команды этапа 3 (реализовано 2026-12-23)

| Команда | Что выполняет |
|---------|---------------|
| `make test` | unit backend (208 тестов: +67 storage, +20 auth/uploads этапа 4, +31 auth core этапа 5.1 — Argon2id-хеширование/политика/rehash, JWT keyring/kid/previous-key/iat-password_changed_at/role, lockout-прогрессия/cap, WsTicketStore (fake-Redis: NX/TTL/одноразовость/fail-closed), cookie-атрибуты Secure, OpenAPI auth-контракт, CSRF full-origin матрица, ключи ротации JWT, jti; +12 этапа 5.2 — AccessPolicy/enforce_access (JWT/API key scopes/роли, fail-closed policy без scope), `admin:*` только для текущего admin, require_owner 404, кодовая карта AuthError, throttle/prune ApiKeyUsageTracker, OpenAPI-тест поверхности protected/public, API key unit: key_id/role-bound admin scope/generic 401 для inactive/locked, OpenAPI api-keys endpoints), +4 этапа 5.2 audit PR #6 — `api_keys` name validation: все Unicode Cc (C0/DEL/C1/U+0085/U+009F) в любых позициях, валидный Unicode-текст, trim пробелов, границы длины 1..100 + frontend vitest (9) |
| `make test-db` | self-contained прогон на реальном PG17: поднимаются **только postgres/redis/api** (Caddy DB-тестам не нужен; host-порты 80/443 не публикуются — на GitHub runner они заняты) → db-roles → migrate → `tests/db` внутри api-контейнера (176 тестов: storage promote/дедуп/lifecycle, GC grace, детерминированные гонки GC/promote и lock-протокола, integrity sample-защита, trash retention, сироты, preview, recovery, large streaming, гонки quarantine-линка (EEXIST/удаление между exists и stat); +23 uploads/hooks этапа 4 — admission-отказы, offset, finish→quarantine+outbox, идемпотентность, terminate, конкурентные finish/terminate/cleanup, crash-handoff, CHECK-статусов, атомарность квот при конкурентном pre-create, резервы активных сессий и deferred-length, ожидание конкурентного pre-finish синхронного scan, ошибка/повтор scan и recovery, ожидание cleanup'ом активного pre-finish (flock; handoff не удаляется), конкурентный/повторный cleanup active/finished/cancelled, cleanup между ошибкой scan и recovery; +32 auth core этапа 5.1 на реальных PG17+Redis — login/cookie/claims/audit, неразличимость ошибок, lockout-прогрессия и cap, конкурентные failed-logins, JSON/Origin-проверки, refresh-ротация, reuse detection с отзывом семейства, конкурентный refresh (один победитель), rollback без выдачи токена, logout/сессии/IDOR/CSRF, смена пароля с инвалидацией access, ws-ticket на реальном Redis 7.4: GETDEL-версия, TTL, одноразовость, конкурентное потребление, NX-коллизия, Redis-down → 503, created_at сессии через ротации, allowlist full-origin, детерминированные конкурентные refresh vs password/revoke/logout; +10 API keys/authz этапа 5.2 на реальных PG17+Redis — CRUD/валидация/уникальность имени, секрет один раз и SHA256-only, аудит без секретов, IDOR/owner isolation (включая admin), API key auth lifecycle (scopes/expired/revoked/inactive/locked), актуальность роли JWT/API key, троттлинг и конкурентное обновление last_used_at, конкурентное создание с одинаковым именем (201+409), отсутствие секретов в логах/аудите/ошибках, все защищённые endpoints без credentials → 401; +5 audit PR #6 — tus pre-create с API Key обновляет last_used_at через общий resolve_principal, throttle 60 с, invalid auth/scope не обновляют, 5 параллельных pre-create с interval_s=0 безопасны; API create: Unicode Cc/валидный Unicode/trim/границы 100-101; +16 этапа 5.3 Users Admin: RBAC всех 6 endpoints (no auth 401, user/legacy admin:* key/без scope 403, admin:* key 200/201/204), создание/дубликаты/валидация/Argon2id, keyset-пагинация, карточка+used_bytes, PATCH mass assignment/разрешённые поля, наследование/override/сброс/границы per-user quota + /auth/me, немедленное отражение роли на JWT/API key, деактивация (refresh revoked, JWT/API key 401, данные сохранены, аудит один раз), PATCH is_active=false, unlock атомарный/идемпотентный, защита последнего admin, per-user quota override в uploads pre-create/pre-finish; детерминированные конкурентные деактивация и понижение двух последних admin (advisory-lock + recheck, 204/409), конкурентные quota-обновления, rollback изменений при сбое аудита) → down -v; собирает покрытие контейнера (`.coverage.container`). Полный test-profile с Caddy проверяет локальный infra-smoke (`make test-infra`) |
| `make test-fs` | host FS-интеграция `tests/fs` (7: rename/EXDEV/права/recovery/symlinks) |
| `make test-storage-large` | 1 GiB streaming/RAM-тест (плоский RSS, disk-backed `/var/tmp`) |
| `make coverage-gate` | combine host unit + container DB (`.coveragerc` paths); gates: storage ≥85%, backend суммарно ≥80% |

### 2.4 Фактические команды этапа 4 (tus, реализовано 2026-12-24)

| Команда | Что выполняет |
|---------|---------------|
| `make test-tus` | e2e против **реального tusd 2.5 + Caddy + API + PG17** (test-profile + `compose.ci.yml` без публикации host-портов; клиент внутри api-контейнера против `http://caddy`): discovery, auth-отказы, create/chunks/HEAD, обрыв соединения и resume, неверный offset/replay чанка, terminate, deferred length, max-size, expired-cleanup, изоляция internal endpoints, чужой статус → 404 |
| `make test-tus-load` | нагрузочные: 1 GiB с обрывом/resume, 2 GiB, 20 одновременных сессий; RSS API-процесса сэмплируется из /proc (плоский профиль), память tusd — host-side `docker stats`. Storage — disk-backed `/var/tmp/dp-tus-storage` (compose.tus.yml): на tmpfs-`/tmp` записи tusd учитываются в RAM cgroup контейнера и OOM-kill'ят его при лимите 512 MiB |
| `make test-tus-restarts` | устойчивость к перезапускам: реальные `docker compose restart tusd/api` посреди загрузки, resume после рестарта, replay после finish. **Только локально** (host-side, опубликованные порты 80/443; на GitHub runner они заняты) |

CI: job `backend` дополнительно гоняет `tests/fs` (включая 1 GiB); job `database` — `make test-db` + `make coverage-gate`; job `tus` — `make test-tus` + `make test-tus-load`; lint покрывает `tests/fs` и `tests/tus`. Auth-интеграция этапа 5.1 использует реальный Redis из test-profile (сервис `redis`, пароль `/run/secrets/redis_password`, DP_REDIS_* в env api). Gitleaks запускается с `--config=.gitleaks.toml` (узкий allowlist: 4 тест-файла + точные фиктивные литералы; правила не отключены). Restart-набор выполняется локально (в CI не запускается из-за конфликта портов runner'а — фиксируется честно в отчётах).

## 3. Unit-тесты (правила)

- Каждый модуль: публичный интерфейс покрыт; внешние зависимости — моки/фейки (FS — tmp_path, БД — in-memory fake или test-PG для репозиториев).
- Обязательные наборы: state machine задач (все переходы + запретные), идемпотентность создания, backoff/классы ошибок, admission-решения (включая wait/queued при нехватке ресурсов), Dynamic Scheduler-регулирование и Resource Budget Manager (PSI-сценарии таблично, режимы adaptive/performance/conservative, anti-starvation, fallback при недоступных метриках, корректность cgroup-headroom — сценарии A–H RESOURCE §18 таблично: парность max/current одной cgroup, min по цепи предков, siblings, fallback при недоступном parent current, неограниченные уровни, platform ceiling null/admin), QA verdict-логика, сигнатуры MIME, sanitize имён, retention/GC-логика, refresh rotation/reuse, rate-limit/lockout.
- Покрытие (line): ядро (jobs, storage, events, auth, resources, file_security, quality) ≥ 85%; backend суммарно ≥ 80%; frontend shared/ui ≥ 80%. Gate в CI.
- Тесты детерминированы: время/uuid/random — инжектируемые clock/id-провайдеры.

## 4. Integration-тесты

Ключевые сценарии (реальные PG/Redis/FS):

1. **Транзакционность outbox**: создание задачи → jobs+events в одной транзакции; откат при ошибке; relay публикует после коммита; сбой relay до публикации → повторная доставка без дублей состояния.
2. **tus flow**: pre-create отказ (quota/admission), finish → quarantine → scan → ready; повторный finish идемпотентен; expiration cleanup.
3. **Leases**: захват, heartbeat, истечение → sweep → retrying; дубль Celery-сообщения → no-op; зомби-Worker с истёкшим lease не пишет результат.
4. **Отмена**: queued/processing/cooperative; batch cancel; очистка workdir.
5. **Batch**: continue/fail_fast, агрегация статусов, прогресс.
6. **Realtime**: WS ticket auth, fanout, дедуп, catch-up after_seq; SSE fallback; потеря Redis → восстановление доставки.
7. **Storage**: дедуп/ref_count, promote, Range/206/416/ETag, GC grace, integrity sweep, trash retention.
8. **Sandbox**: выход за workdir блокируется, сетевая попытка блокируется, rlimits/timeout срабатывают, классы ошибок верны.
9. **Backup/restore**: цикл backup→verify→scratch restore; file-level restore; retention.
10. **Update flow**: expand→rollout→gates; rollback; plugin staged update/rollback.

## 5. Golden-корпус конвертаций

- Структура: `tests/golden/<family>/<pair>/` — input-файлы (собственные/лицензионно чистые), `expected.json` (страницы, текстовые якоря, SSIM-базлайн, размерные допуски, шрифты), эталонные выходы не коммитятся (генерируются и сравниваются по свойствам).
- Покрытие корпуса: простые/сложные документы (таблицы, изображения, шрифты, кириллица), многостраничные, большие (100+ страниц), сканы для OCR, «плохие» входы (битые, защищённые) → ожидаемые ошибки.
- Процедура верификации пары: конвертация → QA-проверки → метрики в допусках → `verified_pairs` плагина обновляется (CI-артефакт/этапный отчёт). Без этого пара не заявляется (API/UI).
- Регрессия: golden-тесты запускаются на каждом этапе конвертеров (12–17), при обновлении инструментов/плагинов/зависимостей и в nightly CI; деградация метрик за допуски блокирует релиз.
- Допуски калибруются на этапе внедрения семейства и фиксируются в expected.json (изменение допуска — ADR/CHANGELOG).

## 6. Тесты миграций

- `upgrade head` на чистой БД (все ревизии линейно).
- `upgrade` с предыдущей версии на копии production-подобных данных (seed-дамп).
- `downgrade` для обратимых ревизий; необратимые — помечены и покрыты PITR-сценарием.
- Проверка совместимости кода N-1 со схемой N (expand) — smoke-тест в CI обновления.
- Линтер миграций: запрет разрушительных операций без явной метки `contract` + подтверждения.

**Фактически этап 2 (2026-12-21, `tests/db/`, реальный PostgreSQL 17 compose test-profile, запуск `make test-db` и CI job `database`):**
- `test_migrations.py`: upgrade на чистой БД; все 22 таблицы + 11 ENUM в pg_catalog; partial/unique индексы (включая `ux_files_ready_name` с `indnullsnotdistinct`); циклический и deferrable FK; единственный head (`0001`); повторный upgrade — no-op; сохранность детерминированного датасета при повторном upgrade.
- `test_zz_migration_cycle.py`: downgrade base (таблицы и ENUM удалены) → upgrade head (схема восстановлена) → seed.
- `test_constraints.py`: реальные SQL-нарушения — unique idempotency/sha256/token_hash, CHECK размеров/ref_count/priority/progress/username, FK RESTRICT, CASCADE только вспомогательных связей, partial unique имён готовых файлов (включая корень), ENUM, deferrable FK plugins; уникальность корневых папок (`NULLS NOT DISTINCT`: дубликат в корне отклонён; разные имена в корне, одинаковые под разными родителями и у разных владельцев разрешены).
- `test_roles.py`: подключение под каждой ролью — app_rw (доменные операции, audit append-only, без DDL), app_migrator (DDL), app_ro (только чтение), backup (чтение + SELECT последовательностей, без nextval/записи/DDL), отсутствие superuser, default privileges на будущие таблицы.
- `test_events_append_only.py` (review 2026-12-21): app_rw на events — INSERT/SELECT/UPDATE published_at разрешены; UPDATE type/payload и DELETE запрещены; остальные доменные права app_rw и audit append-only не нарушены; каталожные проверки привилегий в `test_migrations.py`.
- `test_seed_bootstrap.py`: идемпотентность seed и сохранность админских изменений; bootstrap-admin (Argon2id D-007, верификация, идемпотентность для admin, конфликт username с ролью user → ошибка без изменения записи, валидация username, отсутствие источника пароля → ошибка).
- Ограничение (честно): production-БД ещё нет — «копия данных» реализована как детерминированный seed-датасет + полный downgrade/upgrade-цикл; проверка N-1→N появится с первой реальной миграцией после развёртывания.

## 7. Contract-тесты API

- Каждый эндпоинт: статус-коды, схема ответа (openapi), error envelope, пагинация, заголовки rate-limit.
- Authz-матрица: user/admin/api-key scopes × эндпоинты; IDOR-негативы (чужие file/job/folder → 404); WS/SSE channel-права.
- Идемпотентность: повтор POST с тем же ключом/телом; конфликт ключа → 409.
- Генерация frontend-типов из OpenAPI в CI: рассинхрон — ошибка сборки.

**Фактически этап 5.2 (2026-12-24, `tests/db/test_api_keys_api.py` + `backend/tests/auth/test_authorization.py`, `make test` / `make test-db`):**
- Authz-модель: unit на `AccessPolicy`/`enforce_access` (JWT роли, API key scopes, fail-closed policy без scope, `admin:*` только для текущего admin), `require_owner` (404, admin только по явному allow_admin), кодовую карту `AuthError`, throttle/prune `ApiKeyUsageTracker`, OpenAPI-поверхность (каждый `/api/v1` маршрут классифицирован public/protected); API key unit: `api_key_id`, role-bound `admin:*`, generic 401 для inactive/locked владельца, unknown/bad prefix, revoked/expired.
- API Keys integration (реальные PG17): CRUD и контракт полей ответа (`GET` — только действующие (не отозванные и не истёкшие), без secret/hash; `POST` 201 с secret один раз, `dpk_`+43, SHA256-only в БД, key_prefix=12 символов, уникальность имени 409 `name_conflict`, запрет unknown scopes/`admin:*` для user, `expires_at` future/timezone-aware, admin может создать `admin:*`), аудит `apikey.create`/`apikey.revoke` без секрета/хеша, идемпотентный DELETE (204 повторно, аудит один раз), чужие/неизвестные ключи → 404 (включая admin), немедленный отзыв.
- Авторизация: все защищённые endpoints без credentials → 401; wrong scheme/bad token → 401; API key на auth-management → 403; API key auth on uploads status (`files:read`) 200, недостаточный scope → 403, expired/revoked/inactive/locked → 401 generic, чужая загрузка → 404, admin JWT → 200, чужая folder в tus pre-create → 404; актуальность роли: демоушен admin → старый JWT 401, admin-key с files:read больше не видит чужую загрузку (404), устаревший `admin:*` → 403; промоушен user → API key получает роль, старый JWT 401.
- Конкурентность/секреты: параллельные запросы с одним API key (5 потоков, barrier) — все 200, без deadlock, `last_used_at` обновляется безопасно; параллельное создание с одинаковым именем — ровно 201+409, одна запись и один аудит; секрет/хеш отсутствуют в логах (caplog DEBUG), audit_log (payload/ip/user_agent) и телах ошибочных ответов.
- Audit PR #6 (2026-12-24): tus pre-create использует общий `resolve_principal()` и обновляет `last_used_at` API Key с throttle 60 с (невалидные credentials/недостаточный scope — не обновляют; параллельные запросы безопасны); валидация имени API Key блокирует все Unicode категории Cc (включая C0/DEL/C1/U+0085/U+009F) до trim, пропускает обычный Unicode и границы длины 100/101.

**Фактически этап 5.3 (2026-12-24, `tests/db/test_users_admin.py`, `test_users_admin_concurrency.py`, дополнение `test_uploads_hooks.py`, `test_migrations.py`, `test_models_metadata.py`):**
- Миграция 0003 `user_quotas`: один head 0003, upgrade/downgrade cycle, существующие данные сохраняются, backfill не выполняется; grants app_rw/app_ro/backup; CHECK `user_bytes >= 0`.
- RBAC/IDOR: все `/users*` без credentials → 401; обычный user JWT → 403; API key с legacy `admin:*` у не-admin → 403; admin key без `admin:*` → 403; admin key с `admin:*` → 200/201/204 на всех 6 endpoints; admin:* после понижения роли → 403; старый JWT admin → 401.
- CRUD: создание user/admin (201, Argon2id hash, пароль не в ответе/аудите), дубликат username → 409 `name_conflict`, невалидные username/role/пароль/extra → 400 `validation_error`; список keyset (limit 2, 3 страницы, порядок created_at DESC/id DESC, invalid limit/cursor → 400); карточка + `quota`/`quota_used_bytes` (файлы + активные сессии, deleted/cancelled исключены), 404; PATCH только is_active/role/quota, mass-assignment поля → 400 без изменений, пустой PATCH/`null` role/is_active/отрицательная/слишком большая quota → 400.
- Квоты: наследование системной 5000 (card/me), override 1000 (только целевой пользователь; /auth/me → 1000), сброс null → удаление строки user_quotas и возврат к 5000, границы 0 и 2^63−1 (2^63 → 400), uploads pre-create и deferred pre-finish используют override/наследование.
- Жизненный цикл: DELETE деактивирует (is_active=false), отзывает refresh-семейства (`account_disabled`), JWT/API key → 401 (generic), повторный DELETE 204 без второго аудита, файлы/папки/upload-сессии сохранены; PATCH is_active=false — те же эффекты (`user.update`); unlock сбрасывает failed_attempts/locked_until, не меняя hash/is_active, повторно 204 без аудита, вход после unlock работает; последний активный admin: DELETE/PATCH role/PATCH is_active → 409 `conflict`, с другим admin операция разрешена, неактивные admin не считаются.
- Конкурентность и rollback: детерминированные interleavings (первая транзакция удерживает advisory-lock, вторая прошла auth и ждёт lock): деактивация двух последних admin → 204+409, активный admin ровно 1, деактивация audit 1; понижение ролей → 200+409, активный admin 1, audit 1; параллельные PATCH quota 1000/2000 → 200+200, финальное значение в {1000,2000}, два аудита; сбой audit.record → 500 `internal_error`, изменения роли/is_active/quota и отзыв refresh откатаны, аудит пуст.

## 8. Frontend-тесты

- Vitest: UI-kit (StatusChip все статусы, DataTable сортировка/выбор/пагинация, EmptyState, ConfirmDialog), формы (zod-схемы, серверные ошибки), stores, theme (контраст токенов ≥ 4.5:1 программно), realtime-менеджер (fallback-цепочка, дедуп, catch-up), tus-hook (resume).
- MSW: сценарии 401→refresh, 429/503→retry-banner, offline.
- Playwright E2E (критические потоки): login/logout; upload с обрывом и resume; convert single + batch; cancel/retry; trash/restore/purge-confirm; preview; theme switch; notifications; settings save; catalog admin install/activate/rollback; system pages live-обновление.
- axe-core: 0 критических нарушений на всех 9 страницах (light/dark).
- Визуальные снапшоты ключевых страниц (light/dark, xs/lg) — допуски калибруются; изменения дизайн-токенов требуют обновления снапшотов осознанно.

## 9. Нагрузочное тестирование (этап 21)

Инструмент: locust (Python, в стеке команды; D-025). Сценарии:

| Сценарий | Нагрузка | Цель |
|----------|----------|------|
| mixed steady | стартовые ориентиры concurrency (office 2, pdf 2, ocr 1, image 2, text 2) как верхний ориентир, 30 мин | подтверждение адаптивного бюджета и отсутствия двойного учёта |
| office peak | 10 задач office подряд, большие docx/pptx | очередь, dispatch latency, PSI |
| ocr heavy | 5 сканов 100+ страниц | timeout, RAM peak, очередь |
| big files | pdf 1–2 GiB upload/download/convert | потоковость (RAM API/worker не растёт линейно), Range, disk |
| batch 100 | 100 items continue | агрегация, справедливость, дренирование |
| stability | mixed 2 ч | утечки памяти, рост очередей, lease expirations |
| upload storm | 20 параллельных tus-загрузок | admission, staging, rate limits |
| sibling pressure | рост/снижение потребления sibling-контейнера в общей родительской cgroup | env_headroom уменьшается/восстанавливается, dispatch gating, гистерезис восстановления (сценарий F) |

Метрики: peak RSS (cgroup memory.peak), p50/p95 длительности, dispatch latency, queue depth, PSI, OOM-kill count, ошибки.

**Критерии подтверждения адаптивной модели (D-042)**: 0 OOM хоста/платформы при защитных лимитах; per-job OOM изолирован; p95 в soft timeout; PSI в порогах; динамический бюджет сходится с фактическим потреблением; очередь дренируется; восстановление после пика без вмешательства; соседние приложения не деградируют при OS-изоляции; protective caps не нарушены ни в одном режиме. Обязательные сценарии — RESOURCE_MANAGEMENT.md §18 (23 сценария: простой/одна задача/много задач/сторонняя нагрузка/исчезновение нагрузки/CPU pressure/memory pressure/disk critical/OOM задачи/потолок платформы/перезапуск Resource Manager/недоступность PSI/разные RAM-CPU/ограниченный контейнер/неизменность ограничений соседей + сценарии A–H корректности cgroup-headroom, §9.1). Результат — уточнённые protective caps/оценки/пороги в settings + ADR + отчёт; исторический профиль 64 GB используется как тестовый ориентир, не как обязательная конфигурация.

### 9.1 Сценарии корректности cgroup-headroom (A–H, D-042 follow-up 2)

Обязательны для Resource Budget Manager: unit — табличный расчёт бюджета с синтетическими cgroup-метриками (детерминированные провайдеры метрик); F и H — дополнительно integration/load. Канонические определения — RESOURCE_MANAGEMENT.md §18 (сценарии 16–23). Во всех сценариях `memory.max` и `memory.current` сопоставляются в пределах **одной и той же** cgroup; вычитать current ребёнка из max родителя запрещено; отсутствие метрик не увеличивает бюджет.

| Сценарий | Условия | Ожидаемый результат |
|----------|---------|---------------------|
| A — родительская cgroup с соседями | parent: max 16 GiB / current 12 GiB (включает siblings); child платформы: max 12 GiB / current 4 GiB | parent headroom 4 GiB, child headroom 8 GiB; env_headroom = 4 GiB (не 8 GiB и не 16 − 4 = 12 GiB) |
| B — лимит родителя строже | parent: max 8 / current 6 GiB; child: max 12 / current 4 GiB | env_headroom = 2 GiB по паре родителя (8 − 6), не 8 − 4 |
| C — лимит ребёнка строже | parent: max 16 / current 6 GiB; child: max 8 / current 4 GiB | env_headroom = 4 GiB по паре ребёнка (8 − 4) |
| D — отсутствует parent current | parent: max 16 GiB, current недоступен; child: max 12 / current 4 GiB | подстановка child current запрещена; parent headroom = 0 (консервативный fallback), запуск новых задач гейтится, degraded_observability, бюджет не увеличивается; пересчёт после восстановления метрик |
| E — несколько уровней предков | grandparent: max 32 / current 20; parent: max 16 / current 12; child: max 12 / current 4 (GiB) | env_headroom = min(12, 4, 8) = 4 GiB; каждый уровень использует собственный current |
| F — динамика sibling usage | условия A; parent current 12 → 15 → 10 GiB | headroom 4 → 1 GiB: запуск новых задач ограничивается; при снижении — восстановление с гистерезисом (recovery_hysteresis), не мгновенно |
| G — уровень без memory.max | parent: max = max (неограничен), current 12 GiB; child: max 12 / current 4 GiB | неограниченный уровень исключён из min; env_headroom = 8 GiB; остальные защитные ограничения (host/platform/per-job) сохранены |
| H — platform ceiling / null=auto | условия A; (а) ceiling.memory_bytes = null, собственная cgroup платформы неограничена; (б) admin P_limit 10 GiB, P_current 4 GiB; (в) null + собственная cgroup платформы max 10 / current 4 GiB | (а) platform term пропущен, capacity ограничена parent headroom 4 GiB (и host-уровнем), без 16 − 4; (б) platform_headroom = 6 GiB, capacity = min(4, 6, host_headroom) = 4 GiB; (в) P_limit = 10 GiB в паре с P_current той же cgroup, platform_headroom = 6 GiB, capacity = 4 GiB, смешения scopes нет |

## 10. Security-тесты

- Чеклист SECURITY.md §19 (порты, TLS public+ACME и LAN/dev, **HSTS только public** (негативный тест), Argon2id, rotation/reuse, scopes/IDOR, tickets, rate/lockout, CORS/CSRF/headers, sandbox, аудит, аудит зависимостей).
- FILE_SECURITY.md §10: EICAR, zip-bomb, JS-PDF, macro-docm, SVG-script/XXE, pixel-bomb, zip-slip, расширение/сигнатура mismatch; **ClamAV fail-closed** (недоступность/ошибка/недостоверный результат → карантин, конвертация запрещена; clean → обработка; угроза → quarantine+событие; повтор после восстановления; off запрещён в production).
- **Offsite-бэкап (D-041)**: restic backup+check, шифрование до передачи, восстановление из удалённого репозитория, недоступность хранилища → alert + локальные наборы целы, потеря ключа → drill детектирует.
- Негативы: path traversal в именах/путях, JWT alg-confusion/expired/подпись, refresh reuse параллельный, ticket reuse, SQL-инъекции (ORM-параметризация), XSS в preview (CSP/sandbox).
- pip-audit / npm audit: критические уязвимости блокируют CI; trivy образов — optional gate этапа 22.

## 11. Chaos/Recovery-тесты

Сценарии RECOVERY.md §9 автоматизируются (compose kill/pause/fill): worker crash, api crash, Redis outage, disk full, object corruption, tool hang, duplicate delivery, WS→SSE→polling, **clamd outage (fail-closed: конвертация запрещена, rescan после восстановления)**, **offsite repository outage (alert, локальные наборы целы)**. Дополнительно adaptive-сценарии (RESOURCE_MANAGEMENT.md §18): сторонняя ресурсоёмкая нагрузка → снижение запуска; исчезновение нагрузки → восстановление; CPU/memory/io pressure → реакции; перезапуск Resource Manager → безопасный старт; недоступность PSI/метрик → консервативный fallback; разные RAM/CPU; ограниченный контейнер; неизменность ограничений сторонних сервисов. Критерий: нет потери данных/невосстановимого состояния; алерты срабатывают; восстановление в RTO; защитные лимиты не нарушены.

## 12. CI-пайплайн (план этапа 1)

```
PR:
  lint (ruff, eslint) → typecheck (mypy, tsc) → unit (pytest, vitest) + coverage gates
  → integration (compose test-profile) → contract → migrations check
  → frontend build + openapi codegen sync → e2e smoke (Playwright)
  → security audit (pip-audit, npm audit)
nightly:
  golden full corpus → e2e full + axe + visual snapshots → chaos suite → load smoke
release gate (этап 22):
  все PR-gates + load profile confirmation + local & offsite restore drill + security checklist (HSTS-only-public, ClamAV fail-closed) + digest pinning
```

Flaky-политика: тест помечается flaky → карантин с issue → починка ≤ 1 этап; молчаливое отключение/скип тестов запрещён (AGENTS.md).

## 13. Тестовые данные

- Только синтетические/собственные документы; реальные пользовательские данные в тестах/CI запрещены.
- Корпус версионируется в репозитории (лицензионная чистота фиксируется в README корпуса).
- Секреты тестового окружения — отдельные, не production.

## 14. Соответствие этапам

Обязательные тесты каждого этапа перечислены в IMPLEMENTATION_PLAN.md (раздел «Обязательные тесты»); данный документ задаёт общие правила и инфраструктуру. Этап 21 консолидирует: полный golden, load-подтверждение адаптивной модели (D-042, 23 сценария RESOURCE_MANAGEMENT.md §18, включая A–H корректности cgroup-headroom, §9.1), security-чеклист (HSTS-only-public, ClamAV fail-closed), chaos (включая clamd/offsite outage и pressure-сценарии), local + offsite restore drill, e2e+a11y.
