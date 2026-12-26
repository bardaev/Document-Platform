# IMPLEMENTATION_PLAN.md — План реализации (23 этапа)

Версия: 1.0 (ЭТАП 0). Принцип Incremental development: строгая последовательность, переход только по критериям приёмки. Последовательность согласована требованием и не меняется исполнителем самостоятельно (отклонение — ADR + подтверждение).

Общие правила:

- Компоненты вводятся инкрементально: полное целевое состояние описано в тематических документах; данный план определяет, на каком этапе какая часть появляется.
- Каждый этап: тесты вместе с реализацией, обновление документации, запись в CHANGELOG.md, отчёт по форме IMPLEMENTATION REPORT.
- «Условия блокировки» — нарушения, при которых переход к следующему этапу запрещён до устранения.
- Этап 0 завершён созданием комплекта документов; переход к этапу 1 — только после подтверждения пользователя.

```mermaid
graph LR
    S0[0 Docs] --> S1[1 Repo/Infra] --> S2[2 DB] --> S3[3 Storage] --> S4[4 Uploads]
    S4 --> S5[5 API/Auth] --> S6[6 Jobs/Celery] --> S7[7 Outbox/Events] --> S8[8 WS/SSE]
    S8 --> S9[9 Plugin SDK] --> S10[10 Registry] --> S11[11 Router]
    S11 --> S12[12 LibreOffice] --> S13[13 PDF] --> S14[14 Pandoc] --> S15[15 Images] --> S16[16 OCR] --> S17[17 ONLYOFFICE]
    S17 --> S18[18 Web UI] --> S19[19 Batch] --> S20[20 Resources/Recovery/Monitoring/Backup/Updates/FileSec]
    S20 --> S21[21 Testing/Security] --> S22[22 Production]
```

---

## Этап 0 — Архитектура и документация

- **Цель:** полный согласованный комплект проектной документации; зафиксированные принципы, решения, риски.
- **Задачи:** изучить требования; проанализировать архитектуру; создать 22 документа; зафиксировать 12 принципов, 23 этапа, модель управления ресурсами (Adaptive Resource Management), статусы, профили качества; описать риски и противоречия; предложить обоснованные решения (ADR).
- **Зависимости:** нет.
- **Ожидаемые результаты:** документы PROJECT/ARCHITECTURE/DATABASE/API/PLUGIN_SDK/CONVERSION_ENGINE/STORAGE/TASK_QUEUE/RESOURCE_MANAGEMENT/SECURITY/FILE_SECURITY/QUALITY_ASSURANCE/RECOVERY/BACKUP_RESTORE/UPDATE_MANAGEMENT/FRONTEND/DEPLOYMENT/TESTING/IMPLEMENTATION_PLAN/DECISIONS/CHANGELOG/AGENTS.
- **Изменяемые компоненты:** только документация (реализация запрещена).
- **Обязательные тесты:** сквозная проверка согласованности документов (константы, статусы, профили, ссылки, отсутствие противоречий); код не создаётся.
- **Критерии приёмки:** 8 критериев требования §16 (все документы созданы; согласованы; противоречия объяснены; 12 принципов; 23 этапа с приёмкой; риски; обоснования стека; нет скрытых критических предположений).
- **Условия блокировки:** отсутствует обязательный документ; нерешённое критическое противоречие; требуется решение пользователя без вопроса.

## Этап 1 — Репозиторий и инфраструктура

**Статус: COMPLETE, принят (2026-12-14, ветка `stage/1-repo-infra`, PR #1 смержен в main).** Критерии приёмки выполнены: сервисы стартуют в правильном порядке (health-условия, все healthy), readiness работает, секреты не в git (gitleaks «no leaks» + .gitignore-тесты), образы запиннены (digest + lock-файлы + манифест инструментов). Обязательные тесты: smoke compose ✓, изоляция портов ✓ (снаружи только 80/443), линтеры/typecheck ✓. GitHub Actions CI: success (прогоны на ветке и на main после merge, run 49320476481). Отчёт — CHANGELOG [0.1.0]. Системный `storage-init` на хосте требует явного sudo (скрипт проверен в безопасном tmp-каталоге).

- **Цель:** каркас monorepo, образы, compose-окружения, CI-скелет.
- **Задачи:** структура репозитория (ARCHITECTURE.md §8); backend-каркас FastAPI (health/readyz, config, logging, telemetry-заготовка); worker-образ с пиннингованными инструментами конвертации; frontend-каркас Vite; compose dev/test-profile (internal-сеть, только caddy публикуется); Caddyfile-каркас; secrets-механизм + .env.example; скрипт подготовки каталогов /srv/document-platform; Makefile; CI (lint ruff/eslint, typecheck mypy/tsc, unit-заготовки); .gitignore/AGENTS-соблюдение.
- **Зависимости:** этап 0 принят.
- **Ожидаемые результаты:** `compose up` поднимает ядро; CI зелёный; порты изолированы; каталоги созданы с правами.
- **Изменяемые компоненты:** backend/core, workers-образ, frontend-каркас, deploy/, CI.
- **Обязательные тесты:** smoke compose (healthz всех сервисов); тест изоляции портов (снаружи только 80/443); линтеры/typecheck в CI.
- **Критерии приёмки:** сервисы стартуют в правильном порядке; readiness работает; секреты не в git; образы запиннены.
- **Условия блокировки:** публикуется порт PG/Redis/worker; CI красный; секреты в репозитории.

## Этап 2 — База данных

**Статус: реализован; замечания независимой проверки (PR #2) исправлены 2026-12-21; ожидает повторной независимой проверки (ветка `stage/2-database`).** Не COMPLETE до независимой приёмки. Реализовано: полная ORM-схема (22 таблицы, 11 ENUM) по DATABASE.md включая D-042-таблицы и почасовые агрегаты; Alembic (линейная история, один head `0001_initial_schema`; upgrade на чистой БД, downgrade, повторный upgrade, сохранность данных при повторном upgrade — на реальном PG17); роли app_rw/app_migrator/app_ro/backup (bootstrap отдельным скриптом от админа БД; app_rw без UPDATE/DELETE на audit_log, без DDL; ни одна роль не superuser); Settings/подключение (psycopg3 async+sync, секреты из файлов); идемпотентный seed defaults из действующих документов; bootstrap-admin CLI (Argon2id D-007, идемпотентный, верификация после создания); проверка каталогов хранения; реальные PG/FS-проверки в readyz. Тесты: unit + migration/constraint/role/integration на реальном PostgreSQL 17 через compose test-profile. Review-исправления (CHANGELOG [0.2.1]): events append-only для app_rw (column-level UPDATE published_at, без DELETE); уникальность корневых папок NULLS NOT DISTINCT; bootstrap-admin конфликт username с ролью user → ошибка без изменения записи. Отчёт — CHANGELOG [0.2.0]/[0.2.1].

- **Цель:** полная схема PostgreSQL по DATABASE.md.
- **Задачи:** SQLAlchemy 2 модели всех таблиц/enums; Alembic initial + политика миграций; роли БД (app_rw/app_migrator/app_ro/backup) и права (audit append-only); settings defaults (adaptive-модель/protective caps, retention, security, QA-пороги); bootstrap-admin CLI (Argon2id); seed-проверки каталогов; retention-заготовка.
- **Зависимости:** этап 1.
- **Ожидаемые результаты:** схема развёрнута миграциями; роли/права применены; defaults записаны; admin создан идемпотентно.
- **Изменяемые компоненты:** backend/app/*/models, migrations/, CLI.
- **Обязательные тесты:** upgrade на чистой БД; upgrade на копии данных; downgrade обратимых; constraint-тесты (unique idempotency/sha256/token_hash, FK RESTRICT, checks); тест прав audit_log.
- **Критерии приёмки:** схема соответствует DATABASE.md; миграции проверены на копии; один head.
- **Условия блокировки:** провал миграции на копии данных; расхождение схемы с документом без ADR.

## Этап 3 — Storage Manager

**Статус: реализован 2026-12-23 (ветка `stage/3-storage`); ожидает независимой проверки.** Не COMPLETE до независимой приёмки. Реализовано: контент-адресуемые objects (SHA256 потоково, дедуп, транзакционный ref_count, seal 0444/0555); crash-safe promote staging→quarantine→objects (+восстановление, идемпотентность по upload_session); структурный scan (сигнатуры/PDF/ZIP/XML/OLE/image, zip-бомбы, активный контент) + ClamAV INSTREAM-клиент с fail-closed режимами (контейнер clamd — этап 20f); workdir задач; trash/restore/purge + retention; GC mark-and-sweep (grace 7 дней из settings); integrity sweep FS↔БД; очистка сирот staging/work; превью/thumbnails MuPDF→libvips; outbox-события в одной транзакции с мутациями (D-002, relay — этап 7) + аудит; CLI storage-gc/integrity/cleanup/preview; coverage-gates (storage 89% ≥85%, backend 90% ≥80%). Операционные default'ы — D-043. Отчёт — CHANGELOG [0.3.0].

- **Цель:** контент-адресуемое хранилище и жизненный цикл байтов.
- **Задачи:** objects (SHA256, дедуп, ref_count, seal 0444); потоковая запись/чтение (чанки 8 MiB); promote staging→quarantine→objects; workdir задач; trash/retention-логика; GC mark-and-sweep (grace 7 дней); integrity sweep (FS↔БД); базовая структурная проверка файла (scan job, maintenance) до ready; генерация превью/thumbnails (MuPDF/libvips) в metadata/; очистка сирот staging/work.
- **Зависимости:** этап 2.
- **Ожидаемые результаты:** Storage Manager API модуля; файлы проходят quarantine→ready; GC и sweep работают.
- **Изменяемые компоненты:** storage/, files/ (модели/сервис жизненного цикла), maintenance-задачи.
- **Обязательные тесты:** unit (ref_count, GC grace, sanitize имён); integration (promote, дедуп, Range-стрим, integrity, trash retention, сироты); тест пикового RAM на файле 1 GiB (не растёт линейно).
- **Критерии приёмки:** инварианты STORAGE.md §10 выполнены; объекты неизменяемы; результат — новый объект.
- **Условия блокировки:** перезапись исходника; файл целиком в RAM; удаление данных без основания.

## Этап 4 — Большие загрузки (tus)

**Статус: реализован 2026-12-24 (ветка `stage/4-tus-uploads`); ожидает независимой проверки.** Не COMPLETE до независимой приёмки. Реализовано: tusd 2.5 (digest-пиннинг) за Caddy (`handle /files/tus/*`, без strip), tus 1.0.0 (creation/creation-with-upload/termination/concatenation/creation-defer-length; expiration — серверный TTL 24 ч, tusd расширение не поддерживает — D-044); hooks pre-create/post-receive/pre-finish/post-finish/post-terminate → `POST /internal/tus` (X-Internal-Token, constant-time + сетевая изоляция + Caddy-инъекция токена); минимальная auth загрузок (JWT HS256 D-006 + ApiKey dpk_ scope files:write, is_active/locked_until; CLI mint-access-token до этапа 5); admission (size cap 5 GiB configurable, quota.user_bytes, disk, clamd on/required fail-closed, folder rights); upload_sessions.id = tus UUID (ChangeFileInfo.ID); миграция 0002 CHECK статусов; критический handoff в синхронном pre-finish (post-finish async в tusd) через StorageManager.promote (SHA256 8 MiB, quarantine, files, outbox file.scan, идемпотентность по upload_session); post-receive монотонный offset с throttle 5 s; terminate/cancel; cleanup просроченных/завершённых сессий + .info/.handoff + сироты, блокировки строк от гонок; GET /api/v1/uploads/{id} (owner/admin, чужие 404); OpenAPI; staging rw для API (D-044). Тесты: unit auth/schemas, integration hooks на PG17 (admission-отказы, идемпотентность, конкурентные finish/terminate/cleanup, crash-handoff), e2e против реального tusd+Caddy (resume после обрыва, replay, deferred, expiry, изоляция internal), load (1 GiB с обрывом, 2 GiB, 20 сессий, плоский RSS), restarts (tusd/API, локально). Отчёт — CHANGELOG [0.4.0].

- **Цель:** resumable-загрузка больших файлов end-to-end.
- **Задачи:** tusd-контейнер за Caddy; hooks (pre-create/post-receive/post-finish/post-terminate) → внутренние эндпоинты API с X-Internal-Token; upload_sessions; потоковый SHA256 post-finish; quarantine + scan job + file.ready событие (минимальный outbox — полная система этап 7); expiration 24 ч + cleanup; статус сессии GET /uploads/{id}; базовый admission загрузки (quota, size cap, disk).
- **Зависимости:** этап 3.
- **Ожидаемые результаты:** загрузка с паузой/докачкой; файл ready после проверки; сироты чистятся. Примечание: на этапах 3–4 scan — структурный (сигнатуры/бомбы/активный контент); полный ClamAV required fail-closed вводится на этапе 20f; production-приёмка (этап 22) требует включённого ClamAV.
- **Изменяемые компоненты:** deploy (tusd, Caddy route), files/uploads, storage hooks, maintenance.
- **Обязательные тесты:** integration tus (create/pause/resume/finish/terminate, отказ pre-create, повторный finish идемпотентен); загрузка 1–2 GiB с обрывом соединения; RAM-профиль tusd/API; expiration cleanup.
- **Критерии приёмки:** докачка после обрыва без потери данных; declared/actual size сверяются; quarantine не отдаётся наружу.
- **Условия блокировки:** потеря байтов при resume; файл доступен до проверки.

## Этап 5 — REST API и авторизация

**Подэтап 5.1 «Authentication Core»: реализован 2026-12-24; принят (PR #5 merged в `main`, коммит 0686342).** D-045: Argon2id (m=65536,t=3,p=4, rehash при login), login + access JWT HS256 15 мин с kid/claims (keyring: current + optional previous), refresh rotation (family_id/parent_id, SELECT FOR UPDATE, строгий reuse detection, коммит до выдачи), logout/сессии (семейства refresh_tokens), смена пароля (отзыв всех семейств + инвалидация access по password_changed_at), brute-force lockout в PG (5 попыток → 15 мин × 2^(n-5), cap 24ч, 429+Retry-After, FOR UPDATE), CSRF/cookie (dp_refresh HttpOnly SameSite=Strict Path=/api/v1/auth Secure по DP_COOKIE_SECURE; X-Requested-With: dp + Origin для refresh/logout/password; login JSON+Origin), WS-ticket (изолированный WsTicketStore на redis-py asyncio: SET ticket:<sha256> EX 30 NX + GETDEL, fail-closed 503), аудит auth.login/auth.lockout/auth.refresh_reuse/auth.logout/password.change/session.revoke; без миграций; rate limiting — вне scope. Тесты: unit (+20), integration PG17 (+17), WS-ticket на реальном Redis (+8). Отчёт — CHANGELOG [0.5.0]. Следующие подэтапы этапа 5 (RBAC, API keys CRUD, Users Admin, File Manager, Audit Manager, Admin API) не начаты.


**Подэтап 5.2 «Authorization и API Keys»: реализован 2026-12-24; принят (PR #6 merged в `main`, коммит f90c8da).** D-046: централизованная модель авторизации (`Principal`, `AccessPolicy`, FastAPI-зависимости `require_access`, `enforce_access`, `require_owner`; роли фиксированы admin/user, PostgreSQL — источник истины), единые ошибки 401/403/404 и IDOR-safe владение; API Keys CRUD (GET только свои неотозванные ключи по контракту §4.1, POST `dpk_`+43 (256 бит) с показом секрета один раз и SHA256-only в БД, scopes из списка с `admin:*` только admin, `name` unique per owner → 409 `name_conflict`, `expires_at` в будущем, DELETE идемпотентный 204/404); аутентификация API key (generic 401, актуальная роль из БД, `admin:*` только для текущего admin, scope-проверка, `last_used_at` throttle + условный UPDATE); аудит `apikey.create`/`apikey.revoke` без секретов; все существующие защищённые endpoints (auth management, api-keys, uploads status, internal tus pre-create) переведены на единый механизм; pre-create чужая folder → 404 `not_found`. Без миграций; D-043/D-044/D-045 не менялись; следующие подэтапы 5.3+ не начаты. Тесты: unit (+12: authorization/API key), integration PG17 (+10: CRUD/IDOR/жизненный цикл/конкурентность/секреты). Отчёт — CHANGELOG [0.5.2].


**Подэтап 5.3 «Users Admin»: реализован 2026-12-24; принят (PR #7 merged в `main`, коммит 82155e0).** D-047: миграция 0003 — таблица `user_quotas` (1:1 с users; `user_bytes bigint NULL CHECK >= 0`, без JSONB; NULL/нет строки = наследовать системную `quota.user_bytes`; backfill не требуется); единая эффективная квота в uploads pre-create/pre-finish, `/auth/me`, карточке пользователя (`quota` + `quota_used_bytes`), изменение квоты под тем же advisory-lock. Endpoints §4.2 только под `AdminPrincipal` (JWT admin или API key `admin:*` с текущей ролью admin): `GET /users` (keyset cursor, created_at DESC/id DESC, limit 1..200 default 50), `POST /users` (201, username `[A-Za-z0-9._-]{3,64}`, role admin|user, Argon2id-политика, дубликат 409 `name_conflict`, extra forbid), `GET /users/{id}` (карточка+квоты, 404), `PATCH /users/{id}` (только is_active/role/quota; `quota:null` сбрасывает override; mass assignment 400; 200 карточка), `POST /users/{id}/unlock` (204 идемпотентно, сброс failed_attempts/locked_until без пароля/is_active), `DELETE /users/{id}` (204 идемпотентно, деактивация без удаления данных, отзыв refresh-семейств). Защита последнего активного admin: advisory-lock `users-admin-invariant` + `FOR UPDATE` строки users + повторный подсчёт в транзакции → 409 `conflict`/rollback; неактивные admin не считаются. Аудит `user.create/update/unlock/deactivate` в той же транзакции, без секретов; повторная деактивация без повторного аудита. Тесты: integration PG17 +16 (включая детерминированные конкурентные деактивацию/понижение двух последних admin, конкурентные quota-обновления, rollback при сбое аудита, наследование/override/сброс/границы квот, RBAC/IDOR/mass assignment/жизненный цикл). Отчёт — CHANGELOG [0.5.3]. Следующие подэтапы 5.4+ не начаты.

**Подэтап 5.4.0 «File Manager: архитектурная спецификация»: подготовлен и исправлен по независимому аудиту 2026-12-26 (ветка `stage-5.4.0-file-manager-architecture`, только Markdown; ожидает утверждения владельцем и повторного аудита).** Документ: `docs/architecture/STAGE_5_4_FILE_MANAGER_ARCHITECTURE.md` (D-048). Stage 5.4 — backend-only, Web UI — этап 18. План подэтапов 5.4.1–5.4.6: files read/download; files mutations; folders CRUD/tree/cycle; folder cascade trash/restore/purge + upload consistency; preview/thumbnail + admin rescan; regression/docs/CI. Миграция 0004 (trash_batches, folders.deleted_at/trash_batch_id, partial unique, trigger, backfill отдельными batch’ами) — проект, не применять без согласования. Блокирующие предусловия: утверждение D-048/API_SPEC-уточнений, решение по deployment-доступам storage (default compose ro для objects/quarantine/trash/metadata) и Redis download limiter. Дополнительно (D-049, proposed/open; не утверждено): O1 — cross-owner read `files:read:any` (по умолчанию admin читает только свои; `admin`/`admin:*` capability не дают); O2 — безопасное удаление quarantined/staged файлов (варианты owner discard / расширение DELETE / admin-операция) — **блокирует часть 5.4.2/5.4.4/5.4.5**; O3 — infected rescan clean не переводит в ready до решения (постоянные `files.infected_at` задаётся при infected и никогда не сбрасывается; `files.scan_history_verified=false` для **ВСЕХ** legacy-статусов staged/quarantined/ready/trashed/deleted — fail-closed backfill в 0004, `scan_status='clean'` не доказательство; `release_blocked` гейт: rescan clean остаётся quarantined, restore файла/folder batch → 409 `release_blocked` атомарно/без частичных изменений/остаётся trashed, legacy ready → download/HEAD/preview/thumbnail 409 `release_blocked`/`preview_available=false`, purge сохраняет маркеры, deleted невосстановим 410; повторные/параллельные clean-rescan/restore не обходят запрет); O4 — purge активной папки с tombstone-потомками остаётся 409 (сознательно), альтернатива proposed; O5 — безопасный возврат доступа к legacy ready/trashed не проектируется (штатно — повторная загрузка как новый файл; альтернативный workflow — только proposed, требует ADR). **Обработка конвертацией (D-048/D-049-O3, Stage 6+/19):** `processing_allowed = (status='ready' AND infected_at IS NULL AND scan_history_verified=true)`; legacy ready запрещён в `POST /jobs`/`POST /batches`/`job_inputs`/Worker (Gate 1/2/3)/retry/recovery/redelivery и существующих queued-заданиях после миграции; blocked → 409 `release_blocked` (API, атомарный rollback) или `failed release_blocked` (`retryable=false`, без чтения/outputs). **Folder batch restore:** восстанавливаются только выбранные `status='trashed'`/`deleted_at IS NULL` объекты batch B; purged `status='deleted'` и tombstone `deleted_at IS NOT NULL` с сохранённым B пропускаются (не active/ready, маркеры/ref_count сохраняются, допустимые не блокируют; tombstone CHECK сохранён); ошибка выбранного blocked/name/gone → атомарный rollback (§6.2/§21.4). **Применение 0004/0005 — stop-the-world (§19.3/§21.6):** maintenance+ingress+**принудительный DB ACL fence** (REVOKE INSERT/UPDATE/DELETE/TRUNCATE и column-level DML у `app_rw`, REVOKE sequence write, проверка `has_*`=false/ownership/членства; `default_transaction_read_only=on` только предохранитель, не fence; runtime не имеет `app_migrator`), остановка всех старых API/tusd/hooks/workers/scanner/recovery/preview, quiescence, migration под `LOCK TABLE files, folders IN ACCESS EXCLUSIVE` + повторный ACL-revoke после DDL/грантов включая `trash_batches`/последовательности + проверка `scan_history_verified=true=0`/count, rollout новой версии paused/readiness-only с `app_rw` SELECT-only, readiness без DML, точное восстановление ACL из snapshot, только затем снятие fence/resume; `DEFAULT true` не доказательство; partial rollout/ошибка → fence/ACL сохраняются; rollback `UPDATE_MANAGEMENT §6` неприменим (только §6.1, старая версия с write не запускается). **Gate 2 (Stage 6+):** Вариант A — token в `job_attempts` текущей попытки (`a.attempt_no = j.attempts`, `finished_at IS NULL`), `jobs.lease_token` не существует; lock order `J(jobs FOR UPDATE) → A(job_attempts текущая попытка FOR UPDATE) → F → X → H → O`; после J/A проверить status/`a.lease_token`/`a.worker_id`/`a.finished_at IS NULL`/`lease_expires_at > clock_timestamp()` (повторно перед open), открытие только fd/hardlink под locks и release до копирования; stale/expired/чужой attempt/A закрыта = Case B no-op без изменений job/job_attempts/events; действующий lease/current A + blocked = Case A `failed release_blocked` с закрытием A (§17/§23.6/§21.5). **D-049-O2 не блокирует 5.4.1:** owner-only read/download собственных файлов может выполняться независимо от O2 после принятия Stage 5.4.0, применения migration 0004 в тестовом контуре и решения по deployment storage mounts/Redis limiter; cross-owner read D-049-O1 в обязательный scope 5.4.1 не входит; реализацию не начинать до приёмки Stage 5.4.0. Явная классификация internal/public событий (текущая `events` не имеет поля категории) — обязательное проектное решение этапа 7, не считать реализованным.
- **Цель:** полный API-контракт файлов/папок/auth + безопасность доступа.
- **Задачи:** Authentication (Argon2id login, JWT access 15 мин, refresh rotation + reuse detection, API keys scopes, ws-ticket issue, sessions, password change, lockout); users admin; files/folders REST (list/get/download Range/preview/thumbnail/patch/trash/restore/purge/rescan); error envelope, request_id, keyset-пагинация, Idempotency-Key middleware; rate limiting (Redis) + заголовки; CORS/CSRF/Origin; security headers Caddy; Audit Manager; OpenAPI + contract-каркас; bootstrap-admin интеграция.
- **Зависимости:** этап 4.
- **Ожидаемые результаты:** API_SPECIFICATION.md §4.1–4.5, 4.10 (частично) реализованы; authz-матрица действует.
- **Изменяемые компоненты:** gateway/, auth/, files/, audit/, deploy/Caddyfile.
- **Обязательные тесты:** contract всех эндпоинтов; authz-матрица + IDOR-негативы; refresh rotation/reuse (включая параллельный); lockout/rate-limit; Range/206/416/ETag/If-Range; CORS/CSRF/headers; аудит-покрытие; pip-audit/npm audit.
- **Критерии приёмки:** контракт соответствует спецификации; security-чеклист auth закрыт; OpenAPI генерируется.
- **Условия блокировки:** IDOR/обход scope; reuse detection не работает; секреты в логах.

## Этап 6 — Job Manager и Celery

- **Цель:** жизненный цикл задач в фоне с надёжностью.
- **Задачи:** Job Manager (create/get/list/cancel/retry, state machine, атомарные переходы); **processing gate D-049-O3 (`TASK_QUEUE.md` §3.1/§3.2):** `processing_allowed = (status='ready' AND infected_at IS NULL AND scan_history_verified=true)` проверяется атомарно при `POST /jobs`/создании `job_inputs` под `F` xact + `File FOR SHARE` (blocked → 409 `release_blocked`, rollback), в Worker Gate 1 (`validating→processing`), Gate 2 непосредственно перед открытием входа и Gate 3 перед promote, при ручном retry (409 `release_blocked`) и на каждом attempt retrying/recovery/redelivery; **lock order `J(jobs FOR UPDATE, ordered job_id) → A(job_attempts текущая попытка FOR UPDATE, ordered job_id/attempt_no) → F → S → R → X → Q → H → O → G` для job-scoped tx; текущая попытка = `SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a`; `lease_token` — только `job_attempts.lease_token` (колонки `jobs.lease_token` нет, миграция не нужна); захват lease под J увеличивает attempts и вставляет A с token в той же tx; Gate 1/2/3: J первым → A FOR UPDATE текущей попытки → проверить status/`a.lease_token`/`a.worker_id`/`a.finished_at IS NULL`/`jobs.lease_expires_at > clock_timestamp()` (повторно перед open) → F→X→H→O → только open fd/hardlink под locks (без copy/read) → commit/release; после release чтение из fd/immutable workdir (inode удерживается при purge/GC); guarded Storage Manager API, прямой доступ к `objects`/`quarantine` запрещён; heartbeat под J→A не продлевает истёкший lease и обновляет только lease-поля jobs условным UPDATE с EXISTS на текущую A (без `jobs.lease_token`); **Case A** действующий lease/current A+blocked → `failed release_blocked` (`retryable=false`, события в tx, закрыть A, без outputs); **Case B** stale/expired/`attempt_no` или token сменился/A закрыта/status другой → no-op без изменений jobs.status/error/attempts/finished_at/job_attempts/events/outbox, только свой workdir/fd cleanup; все UPDATE job_attempts адресуются locked current A, старый Worker не может изменить A нового attempt; leases + heartbeat + job_attempts; Celery app, очереди по семействам, worker-контейнеры с защитными потолками (Docker limits = ceilings, не фиксированные бюджеты; полная динамика — этап 20a/D-042); минимальный dispatch-relay outbox `job.dispatch` (полная Event System — этап 7); retries/backoff/классы ошибок (включая `release_blocked`); cooperative cancel; базовый admission (disk/size/protective caps, стартовая оценка concurrency); test-echo конвертер (фикстура для проверки конвейера, не production-плагин); workdir lifecycle.
- **Зависимости:** этап 5.
- **Ожидаемые результаты:** задача проходит queued→…→succeeded/failed/cancelled/retrying; восстановление по lease.
- **Изменяемые компоненты:** jobs/, workers/, resources/ (статические лимиты), storage workdir.
- **Обязательные тесты:** state machine unit (все переходы + запретные); integration (lease expiry → sweep → retry; дубль доставки → no-op; cancel queued/processing; retry backoff; зомби-lease не пишет результат); **processing gate:** legacy `ready` (`scan_history_verified=false`/`infected_at`) → `POST /jobs` 409 без job/`job_inputs`/outbox; Worker Gate 1/2/3 отказывает после trash/block/object missing; изменение файла между Gate 2 и promote → нет outputs; retry/recovery/redelivery/zombie/queued после миграции не обходят; гонки с trash/rescan/upload; `job_inputs` только через Job Manager; маркеры не сбрасываются; **Gate 2 lease/lock acceptance architecture §21.5 (1–16):** истёкший lease до Gate 2 не открывает объект; recovery первым взял J → старый Worker no-op; Gate 2 первым взял J → recovery ждёт, open только при действующем lease; после смены lease старый Worker не может failed/attempts/events; новый Worker продолжает; два Worker с разными token не проходят Gate 2 одновременно; Case B ничего не пишет, Case A failed release_blocked; rollback/open error освобождает locks/fd/hardlink; большой файл не держит DB locks на copy; heartbeat не оживляет истёкший lease; Variant A: `jobs` не содержит `lease_token`, текущая A однозначна (`a.attempt_no = j.attempts, finished_at IS NULL`), все SQL heartbeat/recovery/Gate без `jobs.lease_token`, старый Worker не может изменить A новой попытки, A-lock J→A→F в deadlock analysis; deadlock-free; **maintenance/readiness-only Worker** — не берёт lease/не consume до resume (§19.3/architecture §21.6); таймауты/kill группы; RAM/процесс-лимиты sandbox-заготовки.
- **Критерии приёмки:** статусы/переходы соответствуют TASK_QUEUE.md (новых статусов нет, Case A `failed release_blocked` retryable=false; Case B stale no-op без изменений job/attempts/events); задача+outbox одна транзакция; конвертация не в HTTP; **processing gate проходит acceptance architecture §21.3 (1–12) и Gate 2 §21.5 (1–16): blocked вход никогда не читается Worker'ом и не даёт outputs/files/ref_count, stale/expired lease/чужой attempt не открывает объект и не меняет задание/job_attempts, J→A→F→X→H→O/G lock order deadlock-free, locks не держатся на copy, прямой доступ к objects/quarantine запрещён, `infected_at`/`scan_history_verified` не сбрасываются.**
- **Условия блокировки:** потеря/дубль состояния задачи; send_task до коммита; Redis как истина.

## Этап 7 — Outbox и Event System

- **Цель:** полная событийная система на PostgreSQL.
- **Задачи:** Event Manager (events taxonomy, конверт, seq); relay (advisory lock, батч, SKIP LOCKED, at-least-once, published_at); Redis pub/sub каналы user/admin; Notification Manager (потребители событий, preferences); троттлинг job.progress; retention events (365д→архив); события файлов/задач/плагинов/системы подключены; dispatch-relay этапа 6 обобщён.
- **Зависимости:** этап 6.
- **Ожидаемые результаты:** события персистентны и доставляются; уведомления создаются из событий.
- **Изменяемые компоненты:** events/, notifications/, jobs/files emit-интеграция.
- **Обязательные тесты:** transactional outbox (откат → нет события); crash relay до/после публикации → без потерь/с дедупом; порядок per-aggregate; throttling; retention; notification-потребители идемпотентны.
- **Критерии приёмки:** событие+сущность одна транзакция; потеря Redis не теряет события (PG).
- **Условия блокировки:** событие потеряно при живом PG; публикация до коммита.

## Этап 8 — WebSocket и SSE

- **Цель:** realtime-доставка с резервированием.
- **Задачи:** WS gateway (ticket redeem одноразовый, hello, subscribe-каналы, права, heartbeat ping/pong, close codes); SSE endpoint (ticket, after_seq, Last-Event-ID); fanout из Redis; catch-up через REST /events; клиентская стратегия WS→SSE→polling (спецификация + тестовый клиент); маскирование ticket в логах; переподписка при потере Redis.
- **Зависимости:** этап 7.
- **Ожидаемые результаты:** живой поток событий в обоих транспортах; догоняние без потерь.
- **Изменяемые компоненты:** events/gateway, auth tickets, deploy (Caddy WS/SSE таймауты).
- **Обязательные тесты:** ticket reuse/expired → отказ; channel-права (user не получает чужие/system); fanout нескольким клиентам; gap seq → catch-up; SSE reconnect Last-Event-ID; Redis outage → восстановление доставки; heartbeat timeout.
- **Критерии приёмки:** WS основной, SSE резервный, REST истина; дедуп по id работает.
- **Условия блокировки:** утечка событий другому пользователю; ticket многоразовый.

## Этап 9 — Plugin SDK

- **Цель:** контракт и изолированное исполнение плагинов.
- **Задачи:** пакет document_platform_sdk (ConverterPlugin/Context/Result, ошибки, манифест JSON-схема); host-runner (файловый протокол context/result/control/progress); sandbox (fs-jail workdir, rlimits AS/CPU/NPROC/FSIZE/CORE, таймауты soft/hard, kill группы, no-network, отдельный uid при возможности, cgroup delegation при доступности); валидация путей; test harness; тестовый плагин-пример.
- **Зависимости:** этап 8 (события для progress), этап 6 (задачи).
- **Ожидаемые результаты:** SDK v1 контракт; плагины исполняются изолированно.
- **Изменяемые компоненты:** sdk/, workers/sandbox runner.
- **Обязательные тесты:** sandbox-побег (выход за workdir, сеть, чтение чужих каталогов) блокируется; timeout/kill; crash → класс ошибки; cancel cooperative; rlimits срабатывают; harness запускает пример; протокол result-схема.
- **Критерии приёмки:** PLUGIN_SDK.md контракт реализован; код плагина не в API/Worker-процессе.
- **Условия блокировки:** успешный побег из sandbox; исполнение в процессе API.

## Этап 10 — Plugin Registry

- **Цель:** управление плагинами и capabilities.
- **Задачи:** plugins/plugin_versions сервисы; install (SHA256 verify, манифест-валидация, security checklist, без исполнения кода); activate (canary в sandbox); disable; uninstall (только disabled); staged update + rollback версии; capabilities-агрегация; health-мониторинг; admin API /plugins; события/аудит; quarantined при crash.
- **Зависимости:** этап 9.
- **Ожидаемые результаты:** реестр управляет жизненным циклом; матрица capabilities доступна Router.
- **Изменяемые компоненты:** plugins/, gateway admin-роуты, events.
- **Обязательные тесты:** lifecycle integration (install→activate→disable→update→rollback→uninstall); checksum mismatch отказ; canary fail → не активируется; quarantined при crash; права admin; аудит.
- **Критерии приёмки:** непроверенный код не исполняется; активация только после canary; rollback одной транзакцией.
- **Условия блокировки:** активация без verify/canary; исполнение при установке.

## Этап 11 — Conversion Router

- **Цель:** маршрутизация конвертаций по capabilities.
- **Задачи:** resolve (сигнатура входа, алиасы, граф capabilities, многошаговые маршруты ≤3, политика выбора engine/health/стоимость); ConversionPlan + resource estimate; профильные параметры от QA; /converters endpoint (verified_pairs пусто до golden); 422 unsupported_conversion + available_targets; интеграция с Job Manager create.
- **Зависимости:** этап 10.
- **Ожидаемые результаты:** задачи создаются с валидным планом; неподдерживаемые пары отклоняются.
- **Изменяемые компоненты:** conversion/, quality/profile_params, jobs create.
- **Обязательные тесты:** routing unit (матрица, multi-step md→html→pdf, выбор движка, inactive/quarantined не выбираются, unverified не доступны); contract /converters; admission-интеграция.
- **Критерии приёмки:** Router не содержит format-specific логики (только граф); план соответствует CONVERSION_ENGINE.md.
- **Условия блокировки:** маршрут на неактивный/непроверенный плагин; конвертация в API.

## Этап 12 — LibreOffice

- **Цель:** office-конвертер с подтверждённым качеством.
- **Задачи:** плагин office-libreoffice (soffice headless, уникальный профиль, filter-опции профилей); шрифты в образе (DejaVu/Liberation/Noto); macro security high; QA-интеграция (structural/mime/pages/fonts/visual_regression SSIM); golden-корпус office-пар; verified_pairs обновление; таймауты/kill; предупреждения подстановки шрифтов.
- **Зависимости:** этап 11.
- **Ожидаемые результаты:** office-пары из матрицы verified; Quality Report с visual-метриками.
- **Изменяемые компоненты:** plugins/office-libreoffice, worker-office образ, quality, golden corpus.
- **Обязательные тесты:** golden office (docx/doc/odt/rtf/xlsx/pptx→pdf, editable-пары); визуальная регрессия в допусках; chaos (зависание → timeout, OOM → transient); подстановка шрифтов → warn; большие xlsx/pptx в лимитах.
- **Критерии приёмки:** заявленные пары verified; QA pass/warn по порогам; исходники неизменны.
- **Условия блокировки:** golden-провал; заявлена пара без тестов; деградация за допуски.

## Этап 13 — PDF

- **Цель:** PDF-операции и конвертации.
- **Задачи:** плагин pdf-core (qpdf linearize/compress/split/merge/rotate/encrypt/decrypt/check; Poppler pdfinfo/pdffonts/pdftotext; MuPDF draw/clean); pdf→png/jpeg/tiff/txt; pdf→pdfa-2b конвейер (Ghostscript через OCRmyPDF); veraPDF в целевом optional-наборе (Q-004 решён: при недоступности pdfa_unverified → максимум warn); golden-корпус; QA structural/pages/fonts.
- **Зависимости:** этап 12 (общий QA-конвейер).
- **Ожидаемые результаты:** pdf-пары verified; операции работают на больших файлах потоково.
- **Изменяемые компоненты:** plugins/pdf-core, worker-pdf, quality, golden.
- **Обязательные тесты:** golden pdf-пары/операции; битый/зашифрованный вход → validation; pdf 1–2 GiB (RAM-профиль); pdfa без veraPDF → warn unverified; split/merge page-count.
- **Критерии приёмки:** матрица pdf verified; «PDF/A валиден» не заявляется без veraPDF.
- **Условия блокировки:** golden-провал; ложное заявление PDF/A-валидации.

## Этап 14 — Pandoc

- **Цель:** текст/разметка-конвертер.
- **Задачи:** плагин pandoc-text (md/rst/html/txt/latex/epub/docx пары); multi-step text→html→pdf через LibreOffice; sandbox без сети; golden-корпус; QA structural/mime/text_layer.
- **Зависимости:** этап 13.
- **Ожидаемые результаты:** text-пары verified; pdf-маршрут через конвейер работает.
- **Изменяемые компоненты:** plugins/pandoc-text, worker-text, router multi-step, golden.
- **Обязательные тесты:** golden text-пары (кириллица, таблицы, списки, изображения в md); multi-step план; сетевые попытки блокируются; большие epub в лимитах.
- **Критерии приёмки:** матрица text verified; direct-pdf Pandoc не заявляется.
- **Условия блокировки:** golden-провал; сеть из sandbox.

## Этап 15 — Images

- **Цель:** image-конвертер и оптимизация.
- **Задачи:** плагин image-core (libvips основной, ImageMagick fallback/compare); пары jpeg/png/webp/tiff/gif/bmp + resize/rotate/optimize; SVG sanitization → растеризация; pixel-bomb защита (лимит пикселей до декодирования); профили (lossless/Q95/WebP80/resize cap); golden; QA structural/mime/size_sanity.
- **Зависимости:** этап 14.
- **Ожидаемые результаты:** image-пары verified; бомбы блокируются.
- **Изменяемые компоненты:** plugins/image-core, worker-image, file_security (svg/pixel), golden.
- **Обязательные тесты:** golden image-пары; SVG script/XXE → sanitize/block; pixel-bomb 100MP+ → block; анимационный gif кадров >1000 → suspicious; EXIF/метаданные по профилю; RAM-профиль больших tiff.
- **Критерии приёмки:** матрица image verified; бомбы не проходят.
- **Условия блокировки:** golden-провал; декодирование бомбы до проверки.

## Этап 16 — OCR

- **Цель:** распознавание и searchable PDF.
- **Задачи:** плагин ocr-core (OCRmyPDF: deskew/rotate/skip-text/optimize/output-type pdfa-2b; Tesseract rus+eng, TSV confidence); image→pdf/txt; pdf→txt при отсутствии слоя; QA ocr_confidence пороги; archival pdfa + veraPDF (целевой валидатор; при недоступности — warn unverified); golden скан-корпус; таймауты 1800/3600, --jobs ≤2.
- **Зависимости:** этап 15.
- **Ожидаемые результаты:** ocr-пары verified; confidence в отчётах.
- **Изменяемые компоненты:** plugins/ocr-core, worker-ocr, quality, golden.
- **Обязательные тесты:** golden ocr (сканы 1/100+ страниц, кириллица+английский, плохое качество → warn/fail по confidence); pdfa archival; пустой слой → fail; timeout длинной задачи → transient; RAM 6GB лимит.
- **Критерии приёмки:** матрица ocr verified; PDF/A-статус честный (veraPDF/unverified).
- **Условия блокировки:** golden-провал; обещание точности без тестов.

## Этап 17 — ONLYOFFICE Adapter (необязательный)

- **Цель:** альтернативный office-движок как optional-адаптер.
- **Задачи:** onlyoffice-контейнер (compose optional profile); плагин-адаптер conversion API (внутренняя сеть — единственное network-исключение sandbox, семафор 1); health-check + fallback на LibreOffice; options.engine выбор; лицензионная заметка AGPL/CE-лимиты (Q-003 решён: адаптер выключен по умолчанию, активация только после отдельного подтверждения лицензии и условий использования); golden-сравнение subset пар.
- **Зависимости:** этап 16.
- **Ожидаемые результаты:** адаптер работает при включении; по умолчанию выключен.
- **Изменяемые компоненты:** plugins/office-onlyoffice, deploy optional, router policy, golden.
- **Обязательные тесты:** adapter integration (optional profile up); недоступность → fallback; семафор/лимит соединений; network-исключение только к documentserver; golden subset.
- **Критерии приёмки:** адаптер не включён по умолчанию; fallback прозрачен; лицензия подтверждена перед активацией.
- **Условия блокировки:** активация без подтверждения лицензии; сеть наружу из sandbox.

## Этап 18 — Material Design Web Interface

- **Цель:** полный веб-интерфейс по FRONTEND.md.
- **Задачи:** дизайн-система (токены MD3 light/dark, типографика, отступы, shape/elevation, motion); UI-kit (Drawer, TopAppBar, Cards, DataTable, Dialogs, Snackbar, Forms, StatusChip, EmptyState, ErrorBoundary); 9 страниц; realtime-менеджер (WS→SSE→polling, дедуп, catch-up); tus-js-client загрузка с resume; openapi-codegen клиент; auth-flow (in-memory access, silent refresh); i18n ru; a11y (фокус, aria, контраст, reduced-motion); иконки Rounded.
- **Зависимости:** этап 17 (все backend-возможности до batch UI; batch-виды включаются на этапе 19).
- **Ожидаемые результаты:** все страницы работают на единой дизайн-системе; E2E-потоки зелёные.
- **Изменяемые компоненты:** frontend/ полностью.
- **Обязательные тесты:** Vitest (UI-kit, hooks, stores, contrast); Playwright E2E (login, upload+resume, convert, cancel/retry, trash/restore, preview, theme, notifications, settings, catalog admin, system live); axe-core 0 critical на 9 страницах light/dark; визуальные снапшоты; codegen-sync.
- **Критерии приёмки:** FRONTEND.md реализован полностью (все разделы §1–3); нет бизнес-логики домена на клиенте; бюджет initial JS соблюдён.
- **Условия блокировки:** critical a11y-нарушения; сломанный критический поток; хардкод токенов/иконок не-Rounded.

## Этап 19 — Batch Processing

- **Цель:** пакетная обработка parent/child.
- **Задачи:** POST /batches (items, policy continue/fail_fast, Idempotency-Key per item); **атомарная проверка `processing_allowed` каждого элемента/каждого `input_file_ids` в одной транзакции до создания parent/children/`job_inputs`/outbox; blocked в любом → 409 `release_blocked` и полный rollback (нет частично созданных заданий); runtime blocked child → `failed release_blocked` без outputs, остальные по `on_error`;** parent-агрегация транзакционно; batch.progress/completed события; cancel-all; справедливость dispatch (пакет не монополизирует очередь); лимит 100 items; UI batch-виды включены (Task Manager tree, Converter batch).
- **Зависимости:** этап 18.
- **Ожидаемые результаты:** batch semantics по TASK_QUEUE.md §8; UI отражает дерево и сводку.
- **Изменяемые компоненты:** jobs/batch, scheduler fairness, frontend batch-виды.
- **Обязательные тесты:** integration (continue/fail_fast, агрегация всех комбинаций, cancel-all, partial success → warn); **blocked-элемент/файл в batch (включая дубли/ошибку середины) → 409 и полный rollback без parent/children/`job_inputs`/outbox; файл заблокирован после создания → affected child failed `release_blocked` без outputs, остальные по policy; retry/recovery не обходят Worker gate;** 100 items нагрузка; fairness с одиночными задачами; UI e2e batch.
- **Критерии приёмки:** статус parent детерминирован из детей; новые статусы не вводятся.
- **Условия блокировки:** неверная агрегация; монополизация очереди.

## Этап 20 — Resource Manager, Recovery, Monitoring, Backup, Updates, File Security

- **Цель:** полная эксплуатационная зрелость (крупный этап; допускается внутренняя декомпозиция 20a–20f без изменения нумерации).
- **Задачи:**
  - 20a Resources (Adaptive Resource Management, D-042): Resource Discovery (ресурсы окружения, cgroups, контроллеры), Resource Monitor (PSI/cgroups/метрики, fallback), Resource Budget Manager (динамический безопасный бюджет, история), Dynamic Resource Scheduler (регулирование запуска новых задач, effective concurrency, anti-starvation, гистерезис, manual pause), три режима adaptive/performance/conservative, protective per-job/per-worker ceilings, isolation_mode detection, good-neighbor diagnostics, alerts.
  - 20b Recovery: lease/dispatch/retry sweeps, startup reconciliation, Redis rebuild, orphan cleanup, integrity_audit полный, emergency disk-режим.
  - 20c Monitoring: OTel traces/metrics/logs, /metrics Prometheus, system overview/resources API + history, структурные логи request_id/job_id, alert-доставка.
  - 20d Backup: daily dump + weekly basebackup + WAL archive + objects rsync/hardlink + manifest + verify + retention + monthly local drill + manual/pre_update + file-level restore; уровень 2 (отдельный диск/NAS) + обязательный шифрованный offsite restic (backup+check+prune) + quarterly offsite drill (D-041).
  - 20e Updates: check/plan/apply flow, maintenance mode, health-gates, expand/contract discipline, rollback, plugin staged update интеграция.
  - 20f File Security: полный конвейер (сигнатуры, zip/pixel-bombs, PDF/Office/SVG активный контент, defusedxml), ClamAV целевой required fail-closed (off только dev, запрещён в production; on_error=allow_with_warning удалён), quarantine-политики, sanitization, rescan/release admin, veraPDF в целевом optional-наборе.
- **Зависимости:** этап 19.
- **Ожидаемые результаты:** все эксплуатационные подсистемы работают; данные защищены и восстановимы.
- **Изменяемые компоненты:** resources/, recovery/, monitoring/, backup/, updates/, file_security/, deploy.
- **Обязательные тесты:** integration каждой подсистемы; backup→verify→scratch restore drill; chaos subset (worker crash, Redis outage, disk full); sandbox/security-бомбы; update/rollback flow; PSI-регулирование табличные сценарии; retention.
- **Критерии приёмки:** local restore drill успешен; offsite restic backup+check успешен; emergency-режимы срабатывают; бэкап verified; обновление/откат по runbook; карантин-политики действуют; ClamAV required fail-closed подтверждён (недоступность/ошибка → конвертация запрещена).
- **Условия блокировки:** провал local/offsite drill; потеря данных в chaos; бэкап без верификации считается валидным; ClamAV fail-closed нарушен; автообновление production.

## Этап 21 — Тестирование и безопасность

- **Цель:** консолидация качества, нагрузки и безопасности; подтверждение адаптивного управления ресурсами (D-042).
- **Задачи:** полный golden-регресс всех семейств; locust-сценарии (mixed/peaks/big files/batch/stability/upload storm, окно offsite под нагрузкой) и **проверка адаптивного управления ресурсами (D-042)**: динамический бюджет, защита соседей, pressure CPU/RAM/IO, восстановление после перегрузки, 23 сценария RESOURCE_MANAGEMENT.md §18 (включая A–H корректности cgroup-headroom: парность max/current одной cgroup, siblings, fallback), разные RAM/CPU и ограниченный контейнер; полный chaos-suite RECOVERY.md §9 (включая clamd outage fail-closed и offsite outage); security-чеклист SECURITY.md §19 + FILE_SECURITY §10 (HSTS только public, ClamAV fail-closed, offsite-шифрование/ключи); e2e full + axe + visual; pip-audit/npm audit (+trivy optional); повторный local + quarterly offsite restore drill; тесты миграций на копии production-данных; документация/CHANGELOG актуализация.
- **Зависимости:** этап 20.
- **Ожидаемые результаты:** все gates зелёные; адаптивная модель подтверждена измерениями (корректность динамического бюджета и определения доступной ёмкости, отсутствие двойного учёта потребления, адаптация к изменению нагрузки, соблюдение protective ceilings, корректная работа на разных конфигурациях, безопасность при недоступности метрик, восстановление после перегрузки); защитные параметры уточнены; уязвимости закрыты; offsite-копия восстановима.
- **Изменяемые компоненты:** tests/ (load, chaos, security), settings (уточнённые protective caps/оценки/пороги), документация.
- **Обязательные тесты:** весь перечень TESTING.md §5–11; критерии подтверждения адаптивной модели RESOURCE_MANAGEMENT.md §11 (корректность бюджета/ёмкости, отсутствие двойного учёта, null/fallback, разные конфигурации); ClamAV fail-closed сценарии; offsite backup/check/restore.
- **Критерии приёмки:** 0 OOM хоста/платформы при защитных лимитах; per-job OOM изолирован; p95 в timeout; PSI в порогах; динамический бюджет сходится с фактическим потреблением; защита соседей подтверждена (при OS-изоляции); поведение при pressure CPU/RAM/IO и восстановление после перегрузки проверены (23 сценария RESOURCE §18, включая A–H cgroup-headroom); работа на разных RAM/CPU и в ограниченном контейнере; protective caps не нарушены ни в одном режиме; 0 critical уязвимостей/a11y; HSTS только public; ClamAV fail-closed работает; chaos без потери данных; local + offsite drill успешны.
- **Условия блокировки:** критическая уязвимость; потеря данных в любом сценарии; адаптивная модель не подтверждена (корректность бюджета/ёмкости, отсутствие двойного учёта, адаптация, protective ceilings, разные конфигурации, fallback при недоступности метрик, восстановление после перегрузки) и защитные параметры не уточнены ADR; offsite не восстановим; ClamAV fail-closed нарушен; flaky-тесты скрыты.

## Этап 22 — Production Deployment

- **Цель:** production-развёртывание на Personal Server.
- **Задачи:** production compose с digest-пиннингом; hardening (non-root, read-only, cap_drop, no-new-privileges, firewall/DOCKER-USER); **целевой TLS public + ACME** (домен определяется здесь), HSTS только public, LAN/VPN доверенные сертификаты + доверие CA; секреты сгенерированы/ротированы (включая restic/offsite); миграции на production-БД; bootstrap-admin + смена пароля; **фактические ресурсы хоста обнаружены (Resource Discovery), protective ceilings/admin limits подобраны под окружение** (Q-007/D-042); первый production backup + verify + local drill; **настройка обязательного offsite-хранилища + restic backup/check + offsite restore drill**; ClamAV required fail-closed подтверждён; smoke-чеклист DEPLOYMENT.md §9; alert-доставка проверена; операторские runbook переданы; релизный тег + CHANGELOG; план отката готов.
- **Зависимости:** этап 21 принят.
- **Ожидаемые результаты:** платформа работает в production; доступ LAN/VPN/интернет через Caddy (public+ACME); восстановление отрепетировано (local + offsite).
- **Изменяемые компоненты:** deploy/ production-конфигурация, операционная документация (runbook), CHANGELOG.
- **Обязательные тесты:** production smoke-чеклист; внешний порт-скан; TLS-проверка всех режимов + **HSTS только public** (негативный тест); canary-конвертация; **ClamAV fail-closed тест**; backup+local drill и offsite backup/check/restore drill на production-данных (scratch); rollback-репетиция.
- **Критерии приёмки:** hardening-чеклист DEPLOYMENT.md §10 закрыт; smoke зелёный; RPO/RTO подтверждены; offsite-копия создана и восстановима; ClamAV required fail-closed; HSTS только public; ресурсы хоста обнаружены, protective ceilings подобраны (D-042); секреты ротированы; документация актуальна.
- **Условия блокировки:** открытый порт внутреннего сервиса; hardening-пункт не закрыт; local/offsite drill не выполнен; offsite не настроен; ClamAV fail-closed нарушен; HSTS вне public; latest-образы.

---

## Сводная таблица зависимостей и результатов

| Этап | Ключевой результат | Зависит от |
|------|--------------------|------------|
| 0 | 22 документа, ADR, риски | — |
| 1 | каркас + compose + CI | 0 |
| 2 | схема БД + миграции | 1 |
| 3 | Storage Manager | 2 |
| 4 | tus-загрузки | 3 |
| 5 | REST + auth + security | 4 |
| 6 | Job Manager + Celery | 5 |
| 7 | Outbox + события + уведомления | 6 |
| 8 | WS + SSE | 7 |
| 9 | Plugin SDK + sandbox | 6, 8 |
| 10 | Plugin Registry | 9 |
| 11 | Conversion Router | 10 |
| 12 | LibreOffice verified | 11 |
| 13 | PDF verified | 12 |
| 14 | Pandoc verified | 13 |
| 15 | Images verified | 14 |
| 16 | OCR verified | 15 |
| 17 | ONLYOFFICE optional | 16 |
| 18 | Web UI MD3 | 17 |
| 19 | Batch | 18 |
| 20 | Adaptive Resources/Recovery/Monitoring/Backup/Updates/FileSecurity | 19 |
| 21 | тесты/нагрузка/безопасность | 20 |
| 22 | production | 21 |

## Правила перехода между этапами

1. Все обязательные тесты этапа зелёные; coverage-gates соблюдены.
2. Критерии приёмки выполнены и зафиксированы в отчёте этапа.
3. Документация обновлена (расхождения — ADR); CHANGELOG дополнен.
4. Условия блокировки отсутствуют.
5. Отклонение от плана/требований — только через DECISIONS.md «предложено» + подтверждение пользователя.
6. Пропуск этапов запрещён; параллельная работа внутри этапа допустима, если зависимости соблюдены.
