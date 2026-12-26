# ARCHITECTURE.md — Архитектура Document Platform

Версия: 1.0 (ЭТАП 0). Ссылки: PROJECT.md (принципы, константы), DECISIONS.md (ADR).

---

## 1. Архитектурный стиль

**Modular Monolith + отдельные процессы Worker** (D-001).

- Одно приложение backend (FastAPI) содержит все доменные модули как Python-пакеты с явными интерфейсами. Модули общаются через интерфейсы и события, а не через прямое обращение к внутренностям друг друга.
- Тяжёлая и опасная работа (конвертация, сканирование, бэкапы, GC) выполняется в отдельных процессах Celery Worker, изолированных от API.
- Микросервисы не вводятся: для Personal Server это неоправданная операционная сложность. Границы модулей выбраны так, чтобы вынос Worker/модуля в отдельный сервис позже не требовал переписывания (см. §10).

## 2. Контекстная диаграмма

```mermaid
graph TD
    subgraph Clients
        WEB[Веб-интерфейс MD3]
        CLI[CLI / скрипты / API-клиенты]
    end
    subgraph Host["Linux Personal Server (Docker Compose)"]
        CADDY["Caddy :80/:443 — TLS, proxy, статика"]
        API["API: FastAPI + Event Relay + WS/SSE Gateway"]
        TUSD["tusd — resumable uploads"]
        WORKERS["Worker-процессы: office / pdf / ocr / image / text / maintenance"]
        BEAT["Celery Beat — расписания"]
        PG[("PostgreSQL 17 — источник истины")]
        REDIS[("Redis 7 — broker, pub/sub, кэш")]
        FS["/srv/document-platform/ — объекты, staging, work, backups"]
        OPT["ClamAV (целевой, required); опционально: ONLYOFFICE, OTel Collector"]
    end
    WEB -->|HTTPS| CADDY
    CLI -->|HTTPS| CADDY
    CADDY --> API
    CADDY --> TUSD
    CADDY -->|static| WEBDIST[frontend dist]
    API --> PG
    API --> REDIS
    TUSD -->|hooks| API
    TUSD --> FS
    WORKERS --> PG
    WORKERS --> REDIS
    WORKERS --> FS
    WORKERS --> OPT
    BEAT --> REDIS
    API --> FS
```

## 3. Процессная модель

| Процесс | Образ/команда | Назначение | Публичный доступ |
|---------|---------------|------------|------------------|
| `caddy` | caddy:2 | Единственный вход: 80/443. TLS, reverse proxy, security headers, статика frontend | да (80/443) |
| `api` | uvicorn app.main:app | REST, WebSocket, SSE, tus-hooks, Event Relay (asyncio task), Admission API | нет (только через Caddy) |
| `tusd` | tusproject/tusd | tus 1.0 uploads, данные в `staging/uploads` | нет (через Caddy `/files/tus/`) |
| `worker-office` | celery -Q office | LibreOffice / ONLYOFFICE-адаптер | нет |
| `worker-pdf` | celery -Q pdf | qpdf / Poppler / MuPDF | нет |
| `worker-ocr` | celery -Q ocr | OCRmyPDF / Tesseract | нет |
| `worker-image` | celery -Q image | libvips / ImageMagick | нет |
| `worker-text` | celery -Q text | Pandoc | нет |
| `worker-maintenance` | celery -Q maintenance | сканирование файлов, GC, бэкапы, sweeps, превью, агрегаты метрик | нет |
| `scheduler` | celery beat | периодические задачи (sweep 30с, samples 5с через maintenance, backup 02:30, retention) | нет |
| `postgres` | postgres:17 | БД + WAL-архив в `backups/wal` | нет |
| `redis` | redis:7 | broker/pubsub/cache, AOF everysec, maxmemory-policy noeviction для broker-БД | нет |
| `clamav` (целевой, required) | clamav/clamav | антивирусное сканирование quarantine (fail-closed, D-017) | нет |
| `onlyoffice` (optional) | onlyoffice/documentserver | conversion API адаптера | нет |
| `otel-collector` (optional) | otel/opentelemetry-collector | приём OTLP, экспорт во внешние системы | нет |

Правила:

- Порты PostgreSQL, Redis, tusd, Worker, ONLYOFFICE **не публикуются** на хост; только внутренняя docker-сеть. Публичны исключительно 80/443 Caddy (SECURITY.md §9).
- Каждый Worker-семейство — отдельный контейнер с защитными потолками (Docker limits = ceilings, не фиксированные бюджеты); фактическая параллельность и потребление регулируются динамически внутри потолка платформы (Adaptive Resource Management, D-042, RESOURCE_MANAGEMENT.md). Образ Worker общий, различаются очереди/потолки/переменные.
- Event Relay работает внутри `api` как asyncio-задача; для будущего multi-instance — leader election через PostgreSQL advisory lock (D-002).
- Конвертеры запускаются Worker как **дочерние subprocess в sandbox** (отдельный процесс, rlimits, опционально дочерняя cgroup, без сети, fs-jail в `work/<job_id>`), а не внутри процесса Python (D-012).

## 4. Модули backend

Каждый модуль — пакет `app/<module>` с публичным интерфейсом (`service.py` / `interfaces.py`), моделями и тестами. Зависимости направлены «внутрь домена»: модули не импортируют внутренности соседей, только их интерфейсы. Инфраструктурные адаптеры (БД, Redis, FS, subprocess) инжектируются.

### 4.1 API Gateway

- **Ответственность:** единая точка входа REST/WS/SSE; маршрутизация `/api/v1/*`; версионирование; OpenAPI-схема; единый error envelope; request_id; пагинация; Idempotency-Key; CORS; проксирование tus не выполняет (это Caddy).
- **Интерфейсы:** HTTP-роутеры FastAPI; middleware (auth, rate-limit, request-id, error handling); зависимости `get_current_principal`.
- **Зависимости:** Authentication, все доменные сервисы (через интерфейсы), Audit Manager.
- **Не делает:** бизнес-логику конвертации, хранение файлов, прямую работу с Celery broker (только через Job Manager).

### 4.2 Authentication

- **Ответственность:** пользователи, пароли (Argon2id), login/logout, JWT access, refresh rotation + reuse detection, API-ключи, WebSocket tickets, блокировки перебора, bootstrap администратора.
- **Интерфейсы:** `authenticate(password) -> principal`, `issue_tokens`, `rotate_refresh`, `verify_access_jwt`, `verify_api_key`, `issue_ws_ticket`, `redeem_ws_ticket`, `change_password`, `revoke_sessions`.
- **Зависимости:** PostgreSQL (users, refresh_tokens, api_keys), Redis (счётчики rate-limit, одноразовые tickets), Audit Manager, Event Manager (auth-события в аудит).
- **Инвариант:** состояние блокировок и семейств refresh-токенов — в PostgreSQL; Redis только для эфемерных счётчиков (D-034).

### 4.3 File Manager

- **Ответственность:** метаданные файлов и папок, права владельца, жизненный цикл файла (staged → quarantined → ready → trashed → deleted), переименование/перемещение, поиск/фильтры, корзина и восстановление, инициирование проверок и превью.
- **Интерфейсы:** `register_upload`, `finalize_upload(tus_id)`, `list_files`, `get_file`, `move`, `rename`, `trash`, `restore`, `purge`, `create_folder`, `list_folder`.
- **Зависимости:** Storage Manager (объекты), File Security (сканирование), Job Manager (задачи сканирования/превью), Event Manager, Audit Manager, PostgreSQL.
- **Инвариант:** File Manager не читает/пишет байты файлов напрямую — только через Storage Manager.

### 4.4 Storage Manager

- **Ответственность:** контент-адресуемое хранилище объектов (SHA256), дедупликация и ref_count, потоковая запись/чтение, promotion staging → objects, HTTP Range-стриминг, work-каталоги задач, quarantine/trash на уровне FS, GC, очистка временных данных, потоковое хеширование; **guarded выдача входов задания (`open_job_input`) с проверкой processing gate/lease под locks; Worker/плагин не открывает objects/quarantine напрямую.**
- **Интерфейсы:** `store_stream(stream, expected_sha256?) -> object`, `get_object`, `open_range(object, start, end)`, `open_job_input(job_id, file_id, lease_token)` (Gate 2, Вариант A: `J`=`jobs FOR UPDATE` первым → `A`=`job_attempts текущая попытка FOR UPDATE` (`a.attempt_no = j.attempts, finished_at IS NULL`; token источник истины — `job_attempts.lease_token`, колонки `jobs.lease_token` нет) → проверка `status`/`a.lease_token`/`a.worker_id`/`jobs.lease_owner`/`lease_expires_at > clock_timestamp()` под lock → F→X→H→O, `processing_allowed`/object/sha, **только open fd/hardlink под locks без copy/read**, commit/release; stale/expired/чужой attempt → no-op без изменений job/attempts; blocked при valid lease → failed release_blocked с закрытием A), `promote(staging_path) -> object`, `incref/decref`, `allocate_workdir(job_id)`, `cleanup_workdir`, `gc`, `verify_object`.
- **Зависимости:** файловая система `/srv/document-platform/`, PostgreSQL (objects), Event Manager.
- **Инвариант:** объекты неизменяемы; путь объекта детерминирован `objects/<sha[0:2]>/<sha[2:4]>/<sha>`; никаких файлов в БД; никаких целых файлов в RAM.

### 4.5 Job Manager

- **Ответственность:** создание задач (single/batch) с Idempotency-Key, state machine статусов, приоритеты, отмена, повторы, leases/heartbeat, parent/child агрегация, привязка входов/выходов, Quality Report на задаче; **processing gate D-049-O3:** `processing_allowed = (status='ready' AND infected_at IS NULL AND scan_history_verified=true)` при создании `POST /jobs`/`POST /batches`/`job_inputs` (атомарно под `F` xact + `File FOR SHARE`; blocked → 409 `release_blocked` и полный rollback), Worker Gate 1/2/3, ручном retry (409 `release_blocked`), автоматическом retry/recovery/redelivery и для существующих queued-заданий после миграции; **lock order `J(jobs FOR UPDATE, ordered job_id) → A(job_attempts текущая попытка FOR UPDATE, ordered job_id/attempt_no) → F → S→R→X→Q→H→O→G` для job-scoped tx; текущая A = `job_attempts(a.attempt_no = j.attempts, finished_at IS NULL)`, `lease_token` только в `job_attempts` (не в jobs; миграция не нужна); Gate 1/2/3 берут J первым, затем A, проверяют `a.lease_token`/`a.worker_id`/`a.finished_at IS NULL`/`jobs.lease_expires_at > clock_timestamp()` под lock; Case A (действующий lease/current A + blocked) → `failed release_blocked` (`retryable=false`), закрыть A, без чтения/outputs; Case B (stale/expired/attempt_no или token сменился/A закрыта/status другой) → no-op без изменений jobs/job_attempts/events/outbox, только свой workdir/fd; все UPDATE job_attempts адресуются locked current A; heartbeat не продлевает истёкший lease и не использует `jobs.lease_token` (SQL с EXISTS на текущую A); Recovery/lease sweep берёт J→A, ждёт короткий J/A lock и закрывает A при worker_lost.**
- **Интерфейсы:** `create_job`, `create_batch`, `get_job`, `list_jobs`, `cancel`, `retry`, `acquire_lease`, `heartbeat`, `transition(status)`, `attach_result`, `dispatch` (через Outbox).
- **Зависимости:** PostgreSQL (jobs, job_attempts, job_inputs/outputs), Outbox/Event Manager (одна транзакция!), Conversion Router (выбор маршрута при создании), Admission Controller (проверка при создании), Resource Scheduler.
- **Инвариант:** задача + `job_inputs` + outbox-событие `job.dispatch` — одна транзакция после проверки всех входов; прямые вызовы `.delay()` внутри транзакции запрещены; **blocked/legacy `ready` вход не читается Worker'ом и не даёт outputs/files/ref_count; Gate 2 перед чтением (J → A текущей попытки/lease/expiry → open fd/hardlink под locks → release до copy) и Gate 3 перед promote обязательны; stale/expired lease/чужой attempt не открывает объект и не меняет job/attempts; `infected_at`/`scan_history_verified` не сбрасываются.** Для stop-the-world migration 0004/0005 (architecture §19.3) Worker новой версии стартует в maintenance/readiness-only (без lease/consume/записи) до resume.

### 4.6 Conversion Router

- **Ответственность:** выбор плагина/конвейера для пары (input_format → target_format, profile), проверка capabilities, построение плана конвертации (steps), оценка ресурсного класса задачи.
- **Интерфейсы:** `resolve(input_mime, target_format, profile, options) -> ConversionPlan`, `estimate_resources(plan) -> ResourceClass`.
- **Зависимости:** Plugin Registry (активные capabilities), QUALITY_ASSURANCE (профиль → параметры), конфигурация.
- **Не делает:** саму конвертацию (это Worker/плагины).

### 4.7 Plugin Registry

- **Ответственность:** каталог установленных плагинов и версий, статусы (installed/active/disabled/quarantined), агрегация capabilities в единую матрицу, health плагинов, staged-обновления и rollback версий.
- **Интерфейсы:** `list_plugins`, `get_manifest`, `register(plugin_version)`, `activate`, `disable`, `capabilities_matrix`, `record_health`.
- **Зависимости:** PostgreSQL (plugins, plugin_versions), Plugin SDK (валидация манифеста), Update Manager, Event Manager, Audit Manager.

### 4.8 Plugin SDK

- **Ответственность:** контракт плагина: манифест, capabilities, entrypoint-протокол, sandbox-исполнение, версия совместимости SDK. Поставляется как пакет `document_platform_sdk` (этап 9).
- **Интерфейсы:** базовые классы `ConverterPlugin`, `ConversionContext`, `ConversionResult`, `QualityHook`; загрузчик и валидатор манифеста; sandbox-runner.
- **Зависимости:** Resource Manager (лимиты), Storage Manager (workdir), FILE_SECURITY (проверка пакета при установке).
- **Инвариант:** код плагина исполняется только в Worker-sandbox, никогда в API-процессе.

### 4.9 Event Manager

- **Ответственность:**Transactional Outbox (таблица `events` с `published_at`), relay-публикация в Redis pub/sub, долговременная история событий, схема конверта события, seq-монотонность, fanout-подписки WS/SSE, retention истории.
- **Интерфейсы:** `emit(event) в рамках транзакции вызывающего`, `relay_loop`, `subscribe(channel)`, `history(after_seq, filters)`.
- **Зависимости:** PostgreSQL, Redis pub/sub.
- **Инвариант:** событие пишется в той же транзакции, что и изменение состояния; relay — at-least-once; потребители идемпотентны.

### 4.10 Notification Manager

- **Ответственность:** пользовательские уведомления (job_done, job_failed, batch_done, quarantine_detected, resource_alert, backup_failed, update_available, plugin_error), прочитано/не прочитано, настройки доставки.
- **Интерфейсы:** `notify(user, type, payload)`, `list`, `mark_read`, `mark_all_read`, `preferences`.
- **Зависимости:** Event Manager (потребитель доменных событий), PostgreSQL (notifications), WS/SSE Gateway.
- **Правило:** уведомления создаются только из событий; произвольная отправка из бизнес-кода запрещена.

### 4.11 Resource Manager

- **Ответственность:** Adaptive Resource Management (D-042). Подсистемы: **Resource Discovery** (ресурсы окружения/хоста, cgroups, контроллеры, swap — не считать весь хост доступным внутри контейнера), **Resource Monitor** (PSI/cgroups/системные метрики, потребление Worker/задач, fallback при недоступности), **Resource Budget Manager** (динамический безопасный бюджет с учётом соседей/резерва/инфраструктуры/прогнозов/режима/admin ceilings). Хранение samples/истории бюджета/статистики, применение защитных лимитов (потолки + per-task rlimits/cgroups), обнаружение перегрузок, публикация resource/budget-событий.
- **Интерфейсы:** `discover()`, `sample()`, `current_state()`, `compute_budget()`, `limits_for(family)`, `enforce_task_limits(subprocess)`, `alerts()`.
- **Зависимости:** /proc, cgroups v2 FS (собственные cgroup платформы), PostgreSQL (resource_samples, resource_budget_history, resource_usage_stats, settings), Event Manager. Не изменяет cgroups/systemd/Docker сторонних сервисов; Worker без Docker socket.

### 4.12 Admission Controller

- **Ответственность:** решение о приёме загрузок и о запуске задач в рамках динамического бюджета (D-042): доступность ресурсов, текущая нагрузка/PSI соседей, оценка потребления задачи, ограничения семейства и per-job protective caps, дисковое пространство, количество процессов, возможность безопасного выполнения. При нехватке ресурсов задача остаётся в очереди (dispatch gating), а не отклоняется; 503/429 только для disk-critical/clamav-down/maintenance/quota.
- **Интерфейсы:** `check_upload(user, size) -> Decision`, `check_job(plan) -> Decision`, `check_dispatch(job, budget) -> Decision` (allow / wait(reason) / reject(code, retry_after)).
- **Зависимости:** Resource Manager (Discovery/Monitor/Budget), Storage Manager (capacity), Job Manager (depths), settings.
- **Правило:** отказ/ожидание — машиночитаемый код и причина; проверка повторяется Worker перед стартом (двойной контроль); защитные ограничения не нарушаются.

### 4.13 Resource Scheduler (Dynamic)

- **Ответственность:** Dynamic Resource Scheduler (D-042): выбор момента запуска и подходящего Worker, динамическое регулирование числа одновременно запускаемых задач в пределах безопасного бюджета, учёт требований OCR/Office/PDF/Image/Text и истории фактического потребления, anti-starvation низкоприоритетных задач, снижение при перегрузке/давлении соседей и восстановление после нормализации (гистерезис), ручная пауза dispatch. Основной механизм адаптации — регулирование запуска новых задач; работающие конвертации не приостанавливаются при обычном росте нагрузки.
- **Интерфейсы:** `dispatch_loop`, `effective_concurrency(family)`, `adjust(budget, pressure)`, `pause_dispatch()/resume()`.
- **Зависимости:** Event Manager (outbox `job.dispatch`), Resource Manager (Discovery/Monitor/Budget), Job Manager, Redis/Celery (постановка).
- **Инвариант:** Scheduler не меняет статусы задач сам — только Job Manager через транзакции; защитные per-job/per-worker/platform лимиты не нарушаются ни в одном режиме.

### 4.14 Recovery Manager

- **Ответственность:** обнаружение «зависших» задач (expired lease), reconciliation при старте, повторная диспетчеризация потерянных задач, аудит целостности объектов (SHA256 sweep), очистка осиротевших staging/work, восстановление после потери Redis.
- **Интерфейсы:** `sweep_leases`, `startup_reconcile`, `redis_rebuild`, `integrity_audit`, `orphan_cleanup`.
- **Зависимости:** Job Manager, Storage Manager, Event Manager, Resource Manager, PostgreSQL.

### 4.15 File Security

- **Ответственность:** валидация загруженных файлов (размер, расширение/MIME/сигнатура), детекция zip-bomb и активных конструкций PDF/Office/SVG, антивирус (ClamAV required fail-closed, D-017), карантин, политика block/warn/allow, sanitization-опции.
- **Интерфейсы:** `scan(file) -> ScanReport`, `quarantine`, `release`, `policy_for(mime)`.
- **Зависимости:** Storage Manager, File Manager, Job Manager (задачи сканирования), ClamAV (required fail-closed), Event Manager, Audit Manager.

### 4.16 Quality Assurance

- **Ответственность:** профили (fidelity_first/editable/archival/compact), конвейер проверок результата (структура, MIME, страницы, шрифты, PDF/A, visual regression SSIM, OCR-confidence), Quality Report и verdict, пороги.
- **Интерфейсы:** `profile_params(family, profile)`, `verify(plan, input, output) -> QualityReport`, `verdict(report)`.
- **Зависимости:** Poppler/MuPDF/ImageMagick/qpdf/veraPDF (целевой валидатор PDF/A), Storage Manager, Job Manager (запись отчёта), Conversion Router (параметры профиля).

### 4.17 Backup Manager

- **Ответственность:** расписание и выполнение бэкапов (pg_dump + objects snapshot + manifest + WAL), верификация checksums, retention, restore-процедуры, отчёты и события.
- **Интерфейсы:** `run_backup(kind)`, `verify(backup_id)`, `list`, `restore(backup_id, scope)`, `retention_cleanup`.
- **Зависимости:** PostgreSQL (pg_dump, WAL archive), Storage Manager (objects), Event Manager, Audit Manager, Resource Manager (окно низкой нагрузки).

### 4.18 Update Manager

- **Ответственность:** контролируемые обновления: проверка версий образов, backup-first, expand/contract миграции, поэтапный rollout контейнеров, health-gates, rollback; staged-обновления плагинов (verify → approve → canary → activate).
- **Интерфейсы:** `check_updates`, `plan_update`, `apply_update`, `rollback`, `plugin_update_flow`.
- **Зависимости:** Backup Manager, Alembic, Plugin Registry, Docker/compose (вручную/скрипт), Event Manager, Audit Manager.
- **Правило:** автоматическое самообновление production запрещено; применение — явная команда администратора.

### 4.19 Monitoring

- **Ответственность:** OpenTelemetry traces/metrics/logs, health/ready-эндпоинты, Prometheus-эндпоинт `/metrics` (внутренний), структурное логирование с request_id/job_id, системные сводки для страниц System Overview/Resources.
- **Интерфейсы:** `setup_telemetry`, `healthz`, `readyz`, `system_overview`, `resource_series`.
- **Зависимости:** Resource Manager, Job Manager, Plugin Registry, Backup Manager, OTel SDK/exporters.

### 4.20 Audit Manager

- **Ответственность:** append-only журнал значимых действий (auth, файлы, задачи, плагины, админ-операции, бэкапы, обновления): кто/что/когда/откуда/результат.
- **Интерфейсы:** `record(actor, action, target, payload, ip, ua)`, `query(filters)`.
- **Зависимости:** PostgreSQL (audit_log). Запись аудита — в той же транзакции, что и действие, где это возможно; для внешних событий — отдельной транзакцией сразу после.
- **Инвариант:** UPDATE/DELETE audit_log запрещены на уровне прав БД; retention — через архивацию, не удаление (по умолчанию хранится бессрочно, архивация в бэкапы).

## 5. Матрица зависимостей (кратко)

```
API Gateway → Authentication, File Manager, Job Manager, Plugin Registry,
              Notification Manager, Monitoring, Audit Manager, Event Manager(history)
File Manager → Storage Manager, File Security, Job Manager, Event Manager, Audit
Job Manager → Conversion Router, Admission Controller, Event Manager(outbox), Audit
Conversion Router → Plugin Registry, Quality Assurance(profiles)
Worker → Plugin SDK(runner), Job Manager(leases/transitions), Storage Manager,
         Quality Assurance, Resource Manager(limits), Event Manager(outbox)
Event Relay → PostgreSQL(outbox), Redis(pubsub)
WS/SSE Gateway → Authentication(tickets), Redis(pubsub), Event Manager(history)
Resource Scheduler → Event Manager, Resource Manager, Job Manager, Celery
Recovery Manager → Job Manager, Storage Manager, Resource Manager
Backup/Update/Recovery → PostgreSQL, Storage Manager, Event Manager, Audit
```

Запрещённые зависимости: frontend → БД/Redis/FS напрямую; API → исполнение плагинов; Worker → публичная сеть (по умолчанию sandbox без сети; ONLYOFFICE-адаптер — исключение через внутреннюю сеть, D-018); любой модуль → Redis как источник истины.

## 6. Ключевые потоки данных

### 6.1 Загрузка файла (tus)

```mermaid
sequenceDiagram
    participant C as Клиент
    participant K as Caddy
    participant T as tusd
    participant A as API (hooks)
    participant S as Storage Manager
    participant W as worker-maintenance
    C->>K: POST /files/tus/ (Authorization: Bearer)
    K->>T: proxy
    T->>A: pre-create hook (auth, quota, admission, size cap)
    A-->>T: allow + upload_id (запись upload_sessions)
    C->>T: PATCH chunks (resumable)
    T->>A: post-finish hook
    A->>S: streaming SHA256 + promote staging→quarantine
    A->>A: file(status=quarantined) + outbox file.scan в одной транзакции
    A->>W: dispatch scan job (через relay)
    W->>W: File Security scan (+ClamAV required fail-closed)
    W->>S: promote quarantine→objects (ref_count++)
    W->>A: file(status=ready) + outbox file.ready
    A-->>C: WS file.ready → UI обновляет список
```

### 6.2 Конвертация

```mermaid
sequenceDiagram
    participant C as Клиент
    participant A as API
    participant J as Job Manager
    participant R as Event Relay/Scheduler
    participant W as Worker(family)
    participant P as Plugin sandbox
    participant Q as QA
    C->>A: POST /api/v1/jobs (Idempotency-Key)
    A->>J: create_job: Conversion Router.resolve + Admission.check
    J->>J: ТРАНЗАКЦИЯ: jobs row + job_inputs + outbox(job.dispatch)
    A-->>C: 202 {job: queued}
    R->>R: relay читает outbox, Scheduler проверяет concurrency/PSI
    R->>W: Celery task(job_id)
    W->>J: acquire_lease (UPDATE ... WHERE status='queued')
    W->>J: validating → processing (+outbox job.status_changed)
    W->>P: sandbox subprocess: workdir, rlimits, timeout, no-network
    P-->>W: output files
    W->>Q: verify → QualityReport(verdict)
    W->>S: promote outputs → objects (новые объекты)
    W->>J: succeeded/failed + outputs + report + outbox (одна транзакция)
    W-->>C: WS job.progress / job.succeeded (через pub/sub)
```

### 6.3 Realtime-события

- PostgreSQL `events` (append-only, `seq bigserial`) — долговременная история и Outbox (`published_at IS NULL`).
- Relay (в `api`, advisory lock) читает unpublished `FOR UPDATE SKIP LOCKED`, публикует в Redis `events:user:{id}` / `events:admin`, помечает `published_at`.
- WS/SSE Gateway подписан на Redis и раздаёт клиентам. Клиент дедуплицирует по `event.id`, догоняет историю через `GET /events?after_seq=`.
- При обрыве WS → SSE; при недоступности SSE → polling REST. Актуальное состояние сущностей всегда читается из REST (PostgreSQL), события — только уведомления об изменениях.

## 7. Правила консистентности

1. Любое изменение состояния сущности + соответствующее событие — **одна транзакция PostgreSQL**.
2. Публикация в Redis/Celery — только после коммита (relay). Потеря Redis ⇒ Recovery Manager перестраивает pub/sub-подписки и повторно диспетчеризует недоставленные задачи из Outbox/статусов (RECOVERY.md §6).
3. Worker идемпотентен: повторная доставка Celery-сообщения безопасна (lease + проверка статуса; результат пишется только владельцем lease).
4. Файловые операции: сначала байты (staging/work), затем метаданные в транзакции; сироты убирает Recovery/GC. Никогда не наоборот для пользовательских данных.
5. Счётчики (ref_count, quota) обновляются транзакционно; периодический integrity sweep сверяет FS ↔ БД.

## 8. Структура репозитория (план этапа 1)

```
/
├── *.md                      # документация (этот комплект)
├── backend/
│   ├── app/
│   │   ├── main.py           # FastAPI app factory
│   │   ├── core/             # config, logging, telemetry, security utils, errors
│   │   ├── gateway/          # роутеры, middleware, deps
│   │   ├── auth/             # Authentication
│   │   ├── files/            # File Manager
│   │   ├── storage/          # Storage Manager
│   │   ├── jobs/             # Job Manager
│   │   ├── conversion/       # Conversion Router
│   │   ├── plugins/          # Plugin Registry + SDK runtime
│   │   ├── events/           # Event Manager + relay + WS/SSE gateway
│   │   ├── notifications/
│   │   ├── resources/        # Resource Manager + Admission + Scheduler
│   │   ├── recovery/
│   │   ├── file_security/
│   │   ├── quality/
│   │   ├── backup/
│   │   ├── updates/
│   │   ├── monitoring/
│   │   └── audit/
│   ├── workers/              # celery app, tasks, sandbox runner
│   ├── migrations/           # Alembic
│   └── tests/
├── sdk/                      # document_platform_sdk (Plugin SDK)
├── plugins/                  # встроенные плагины-конвертеры (office, pdf, pandoc, image, ocr, onlyoffice)
├── frontend/                 # Vite SPA
├── deploy/                   # compose, Caddyfile, scripts (этап 1/22)
└── tests/                    # integration, e2e, load, golden corpus
```

## 9. Обработка ошибок и наблюдаемость (сквозные)

- Единый error envelope API: `{"error": {"code", "message", "details", "request_id"}}` (API_SPECIFICATION.md §3).
- Каждый запрос: `request_id` (UUID) в логах, трассировке и ответах; каждая задача: `job_id` во всех логах Worker.
- OTel: spans `http.request`, `job.execute`, `plugin.convert`, `qa.verify`, `storage.promote`, `event.relay`; метрики RED + ресурсы + очереди; логи JSON.
- Классификация ошибок задач: `validation`, `unsupported`, `transient` (retry), `permanent`, `resource` (retry с backoff), `quality_failed`, `cancelled`, `worker_lost` (TASK_QUEUE.md §7).

## 10. Путь расширения (без переписывания)

| Будущая потребность | Как расширяется |
|---------------------|-----------------|
| Несколько API-инстансов | relay leader election (advisory lock) уже заложен; WS fanout через Redis pub/sub работает между инстансами; Caddy балансирует |
| Worker на отдельном хосте | Worker общается только с PG/Redis/FS; FS заменяется на сетевой (NFS) или S3-адаптер Storage Manager |
| S3-хранилище | интерфейс Storage Manager уже абстрагирует backend объектов; добавляется адаптер, content-addressed модель сохраняется |
| Новые конвертеры | только плагины через SDK; ядро не меняется |
| Мультитенантность | owner_id во всех сущностях уже есть; добавляются организации и политики доступа |
| Внешний мониторинг | OTLP-экспорт в collector; Prometheus scrape `/metrics`; Grafana опциональна (D-024) |

## 11. Соответствие принципам (проверка)

- API-first: все клиенты используют `/api/v1`, OpenAPI — контракт (принцип 2).
- Plugin-first: format-specific логика только в плагинах (3).
- Quality-first: QA-конвейер обязателен для каждого результата (4).
- Storage-first: потоковые операции, tus, Range, дедупликация (5).
- Reliability-first: PG-истина, outbox-транзакции, leases, идемпотентность (6).
- Security-first: изоляция процессов/sandbox, единственный публичный вход (7).
- Resource-aware: Admission + Scheduler + cgroups (9).
- Recoverable: sweeps, reconciliation, WAL, бэкапы (10).
- Observable: OTel + структурные логи + системные страницы (11).
- Maintainable: модульные границы, пиннинг, expand/contract (12).
- Material Design и Incremental development обеспечиваются FRONTEND.md и IMPLEMENTATION_PLAN.md (1, 8).
