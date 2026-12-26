# DATABASE.md — Схема данных PostgreSQL

Версия: 1.1 (ЭТАП 0; уточнения этапа 2, 2026-12-21). PostgreSQL 17, SQLAlchemy 2 + Alembic, драйвер psycopg3 (D-003).

**Источник истины.** PostgreSQL хранит всё долговременное состояние: файлы/объекты (метаданные), задачи, события (Outbox + история), уведомления, аудит, плагины, настройки, ресурсы, бэкапы. Redis источником истины не является. Файлы в БД не хранятся — только метаданные и ссылки на объекты ФС (STORAGE.md).

DDL ниже — спецификация схемы. **Этап 2 реализован (2026-12-21):** ORM-модели — `backend/app/*/models.py` (единый metadata — `app/models.py`); миграция — `backend/migrations/versions/0001_initial_schema.py` (один head); фактический механизм ролей — §4, seed — §8. Отклонения от иллюстративного DDL зафиксированы inline (§3.1, §3.6).

---

## 1. Соглашения

- PK: `uuid DEFAULT gen_random_uuid()` (исключение: `events`, `audit_log`, `resource_samples` — `bigserial` для монотонной упорядоченности).
- Время: `timestamptz`, UTC, `created_at/updated_at` где применимо.
- Имена: snake_case, множественное число для таблиц.
- FK: `ON DELETE RESTRICT` по умолчанию (защита от случайного удаления); каскады только для чисто вспомогательных связей (job_inputs/outputs).
- JSONB: параметры, отчёты, манифесты — с валидацией на уровне приложения (pydantic/zod-схемы в API).
- Enum-типы PostgreSQL для статусов; добавление значения — миграция `ALTER TYPE ... ADD VALUE` (expand).
- Мягкое удаление пользовательских сущностей (files → trashed), физическое — только по retention/явной команде.

## 2. Перечисления (enum)

```sql
CREATE TYPE user_role        AS ENUM ('admin', 'user');
CREATE TYPE file_status      AS ENUM ('staged', 'quarantined', 'ready', 'trashed', 'deleted');
CREATE TYPE scan_status      AS ENUM ('pending', 'scanning', 'clean', 'infected', 'suspicious', 'skipped', 'error');
CREATE TYPE job_status       AS ENUM ('queued', 'validating', 'processing', 'succeeded',
                                      'failed', 'cancel_requested', 'cancelled', 'retrying');
CREATE TYPE job_type         AS ENUM ('convert', 'batch', 'scan', 'preview', 'backup',
                                      'gc', 'sweep', 'integrity_audit', 'retention', 'aggregate_metrics');
CREATE TYPE job_family       AS ENUM ('office', 'pdf', 'ocr', 'image', 'text', 'maintenance');
CREATE TYPE quality_profile  AS ENUM ('fidelity_first', 'editable', 'archival', 'compact');
CREATE TYPE quality_verdict  AS ENUM ('pass', 'warn', 'fail');
CREATE TYPE plugin_status    AS ENUM ('installed', 'active', 'disabled', 'quarantined');
CREATE TYPE backup_kind      AS ENUM ('daily', 'weekly', 'monthly', 'manual', 'pre_update');
CREATE TYPE backup_status    AS ENUM ('running', 'completed', 'verified', 'failed', 'expired');
```

## 3. Таблицы

### 3.1 users

```sql
CREATE TABLE users (
    id                uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    username          text NOT NULL UNIQUE CHECK (length(username) BETWEEN 3 AND 64),
    email             text UNIQUE,
    password_hash     text NOT NULL,               -- Argon2id encoded string
    role              user_role NOT NULL DEFAULT 'user',
    is_active         boolean NOT NULL DEFAULT true,
    failed_attempts   integer NOT NULL DEFAULT 0,
    locked_until      timestamptz,
    password_changed_at timestamptz NOT NULL DEFAULT now(),
    last_login_at     timestamptz,
    created_at        timestamptz NOT NULL DEFAULT now(),
    updated_at        timestamptz NOT NULL DEFAULT now()
);
```

- Регистрация закрыта; пользователей создаёт admin (D-021). Bootstrap первого admin — CLI `python -m app.cli bootstrap-admin` создаётся на **этапе 2** (Argon2id, идемпотентно); интеграция с полноценной системой авторизации (login/JWT/refresh) — на этапе 5. Уточнение согласовано заданием этапа 2 (2026-12-21).
- `password_hash` — строка argon2-cffi (параметры внутри encoded hash; версионирование параметров поддерживается rehash при login).

### 3.2 refresh_tokens

```sql
CREATE TABLE refresh_tokens (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id      uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    token_hash   text NOT NULL UNIQUE,             -- SHA256 от секрета токена
    family_id    uuid NOT NULL,                    -- семейство ротации
    parent_id    uuid REFERENCES refresh_tokens(id),
    expires_at   timestamptz NOT NULL,
    revoked_at   timestamptz,
    revoke_reason text,                            -- rotated | reuse_detected | logout | password_change | admin
    created_at   timestamptz NOT NULL DEFAULT now(),
    user_agent   text,
    ip           inet
);
CREATE INDEX ix_refresh_family ON refresh_tokens(family_id);
CREATE INDEX ix_refresh_user_active ON refresh_tokens(user_id) WHERE revoked_at IS NULL;
```

Rotation: предъявленный токен помечается `revoked_at=rotated`, выдаётся дочерний в том же `family_id`. Повторное предъявление уже использованного токена ⇒ отзыв всего семейства (`reuse_detected`) + аудит + уведомление (SECURITY.md §4).

### 3.3 api_keys

```sql
CREATE TABLE api_keys (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id     uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name        text NOT NULL,
    key_prefix  text NOT NULL,                     -- 'dpk_' + 8 символов для отображения
    key_hash    text NOT NULL UNIQUE,              -- SHA256 полного ключа
    scopes      text[] NOT NULL DEFAULT '{}',      -- files:read, files:write, jobs:read, jobs:write, admin:*
    expires_at  timestamptz,
    revoked_at  timestamptz,
    last_used_at timestamptz,
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (user_id, name)
);
```

Полный ключ показывается один раз при создании. Scope `admin:*` разрешён только пользователям с ролью admin.

### 3.3.1 user_quotas (этап 5.3, миграция 0003, D-047)

```sql
CREATE TABLE user_quotas (
    user_id    uuid PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    user_bytes bigint CHECK (user_bytes IS NULL OR user_bytes >= 0),
    updated_at timestamptz NOT NULL DEFAULT now()
);
```

- 1:1 с `users`; отсутствие строки или `user_bytes IS NULL` означает наследование системной настройки `settings["quota.user_bytes"]` (байты, `null` = безлимит); строка с непустым `user_bytes` — индивидуальное переопределение.
- Единственный вид квоты — существующий `user_bytes` (хранение); без JSONB. Backfill не выполняется: все существующие пользователи наследуют системное значение.
- Эффективная квота = `user_quotas.user_bytes` (если не NULL), иначе `quota.user_bytes`; используется в `uploads` pre-create/pre-finish (под advisory-lock `upload-quota:<user_id>`), `GET /auth/me` и `GET /users/{id}`. Сброс (`PATCH quota: null`) удаляет строку. `app_rw`: SELECT/INSERT/UPDATE/DELETE; `app_ro`/`backup`: SELECT.

### 3.4 folders

```sql
CREATE TABLE folders (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id   uuid NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    parent_id  uuid REFERENCES folders(id) ON DELETE RESTRICT,
    name       text NOT NULL CHECK (length(name) BETWEEN 1 AND 255),
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    trashed_at timestamptz,
    UNIQUE (owner_id, parent_id, name) NULLS NOT DISTINCT
);
```

Простая иерархия папок (D-020). Корень — `parent_id IS NULL`. Циклы запрещены проверкой в сервисе + триггером (этап 3).

Уточнение review (2026-12-21): `NULLS NOT DISTINCT` (PG15+) обязателен — иначе корневые папки (`parent_id IS NULL`) не подпадают под уникальность и один пользователь может создать несколько корневых папок с одинаковым именем. Реализовано в модели, миграции и проверено на реальном PG17 (включая разные имена в корне, одинаковые имена под разными родителями и у разных владельцев).

### 3.5 objects

```sql
CREATE TABLE objects (
    id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    sha256       char(64) NOT NULL UNIQUE,
    size         bigint NOT NULL CHECK (size >= 0),
    storage_path text NOT NULL,                    -- objects/ab/cd/<sha256>
    ref_count    integer NOT NULL DEFAULT 0 CHECK (ref_count >= 0),
    created_at   timestamptz NOT NULL DEFAULT now(),
    verified_at  timestamptz,                      -- последняя проверка SHA256 sweep
    CHECK (sha256 ~ '^[0-9a-f]{64}$')
);
CREATE INDEX ix_objects_zero_refs ON objects(ref_count) WHERE ref_count = 0;
```

Контент-адресация и дедупликация: один объект — много файлов (`files.object_id`). `ref_count` транзакционен; GC удаляет объекты с `ref_count=0` после grace 7 дней (STORAGE.md §7).

### 3.6 files

```sql
CREATE TABLE files (
    id            uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id      uuid NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    folder_id     uuid REFERENCES folders(id) ON DELETE RESTRICT,
    object_id     uuid REFERENCES objects(id) ON DELETE RESTRICT,
    name          text NOT NULL CHECK (length(name) BETWEEN 1 AND 255),
    size          bigint NOT NULL,
    sha256        char(64) NOT NULL,
    mime_type     text NOT NULL,                   -- определённый по сигнатуре, не по расширению
    declared_ext  text,                            -- расширение исходного имени
    status        file_status NOT NULL DEFAULT 'staged',
    scan_status   scan_status NOT NULL DEFAULT 'pending',
    scan_report   jsonb,
    source        text NOT NULL DEFAULT 'upload',  -- upload | conversion | system
    origin_job_id uuid REFERENCES jobs(id),        -- для результатов конвертации
    created_at    timestamptz NOT NULL DEFAULT now(),
    updated_at    timestamptz NOT NULL DEFAULT now(),
    trashed_at    timestamptz,
    deleted_at    timestamptz
);
-- Уникальность имени — только для готовых файлов (partial unique index ниже);
-- trashed/deleted файлы не конфликтуют с новыми именами в той же папке.
CREATE INDEX ix_files_owner_status ON files(owner_id, status, created_at DESC);
CREATE INDEX ix_files_folder ON files(folder_id) WHERE status = 'ready';
CREATE INDEX ix_files_sha ON files(sha256);
CREATE INDEX ix_files_trashed ON files(trashed_at) WHERE status = 'trashed';
CREATE UNIQUE INDEX ux_files_ready_name ON files(owner_id, folder_id, name)
    WHERE status = 'ready' NULLS NOT DISTINCT;
```

Уточнение этапа 2 (2026-12-21): индекс создан с `NULLS NOT DISTINCT` (PG15+), чтобы уникальность имени готового файла действовала и в корне (`folder_id IS NULL`) — иначе NULL-значения считаются различными и дубликаты в корне возможны. Это усиление, не упрощение схемы; проверено constraint-тестом.

- `object_id` NULL пока файл в staging/quarantine без promote.
- Жизненный цикл: staged → quarantined → ready → trashed → deleted (FILE_SECURITY.md, STORAGE.md).
- Имя sanitизируется (запрет `/`, `\0`, управляющих символов, зарезервированных имён); уникальность готовых файлов в папке — partial unique index.

### 3.6.1 Изменения Stage 5.4 (D-048; release-gate 0004 применена, остальное запланировано)

- **Migration `0004_files_release_gate` (Stage 5.4.0.1, реализована):** добавляет `files.infected_at timestamptz NULL` и `files.scan_history_verified boolean NOT NULL DEFAULT true`; перед DDL/backfill берёт `LOCK TABLE files, folders IN ACCESS EXCLUSIVE MODE`; legacy backfill: `infected_at = COALESCE(updated_at, created_at, now())` только для `scan_status='infected'` при `infected_at IS NULL` (существующий non-null не затирается), затем `scan_history_verified=false` **всем** существовавшим строкам (`staged/quarantined/ready/trashed/deleted`; `scan_status='clean'` не доказательство), с внутритранзакционной проверкой неизменности числа `files` до/после и `scan_history_verified=true = 0` (иначе rollback всей tx). Новые строки после миграции получают default `true`. Downgrade удаляет оба поля и постоянные маркеры — только с backup по `UPDATE_MANAGEMENT §6.1`. Остальные пункты ниже в `0004` не входят и требуют отдельной последующей согласованной миграции.

Проект оставшихся изменений Stage 5.4 (полная спецификация — `docs/architecture/STAGE_5_4_FILE_MANAGER_ARCHITECTURE.md`):
- новая таблица `trash_batches(id uuid PK, owner_id FK users RESTRICT, root_type file|folder, root_id uuid, actor_id FK users NULL, created_at timestamptz)` + grants `app_rw` CRUD, `app_ro`/`backup` SELECT; `files.trash_batch_id`/`folders.trash_batch_id` nullable FK `ON DELETE RESTRICT`; backfill legacy — отдельный batch на каждый legacy trashed object (никакого группового cascade-backfill);
- `folders.deleted_at timestamptz NULL` (логический tombstone), checks `deleted_at IS NULL OR trashed_at IS NOT NULL`, `trashed_at IS NULL OR trash_batch_id IS NOT NULL`; `files` checks `status <> 'trashed' OR trash_batch_id IS NOT NULL`, `trash_batch_id IS NULL OR status IN ('trashed','deleted')`;
- **D-049-O3 (постоянный блок infected, legacy fail-closed):** `files.infected_at timestamptz NULL` — выставляется монотонно `COALESCE(infected_at, now())` при любом `scan_status='infected'`, никогда не сбрасывается (clean-rescan/trash/restore/purge/cleanup/GC); `files.scan_history_verified boolean NOT NULL DEFAULT true` — **false для ВСЕХ legacy-строк** (`staged`, `quarantined`, `ready`, `trashed`, `deleted`): неизменяемой истории сканирований в БД нет, `scan_status='clean'` **не доказывает** отсутствие прошлого infected, доказать нельзя — fail-closed; `true` только у строк, созданных новой версией после полного fence/rollout (DEFAULT true сам по себе не является доказательством истории). Backfill в 0004: `UPDATE files SET infected_at = COALESCE(updated_at, created_at, now()) WHERE scan_status='infected' AND infected_at IS NULL; UPDATE files SET scan_history_verified=false;` (`infected_at` — оценка времени, не доказательство даты; не-infected legacy остаётся NULL). `release_allowed = (infected_at IS NULL AND scan_history_verified=true)`; `release_blocked = NOT release_allowed`; **`processing_allowed = (status='ready' AND release_allowed)`** (плюс owner/object/admission — Job Manager/Worker, см. `TASK_QUEUE.md` §3.1); до отдельного решения владельца release/processing запрещены: rescan clean остаётся `quarantined`; restore выбранного файла/folder batch → 409 `release_blocked` (batch атомарен, остаётся trashed; purged/deleted/tombstone-потомки пропускаются); legacy ready → `preview_available=false`, download/HEAD/preview/thumbnail → 409 `release_blocked`, а также запрещён в `POST /jobs`/`POST /batches`/`job_inputs`/Worker/retry (409 API / `failed` `release_blocked` `retryable=false`, без outputs); legacy deleted → 410, маркеры сохраняются; никакой путь (rescan/restore/trash/purge/cleanup/processing) не сбрасывает `infected_at`/`scan_history_verified=false` и не меняет `false` на `true`. Возврат доступа к legacy `ready`/`trashed` (D-049-O5, proposed/open) не проектируется: штатно — повторная загрузка как новый файл; до решения fail-closed. **Применение 0004/0005 — только stop-the-world по architecture §19.3/UPDATE_MANAGEMENT §4.1:** maintenance+ingress + **принудительный DB ACL write fence** (REVOKE INSERT/UPDATE/DELETE/TRUNCATE на все таблицы, column-level DML-гранты и USAGE/SELECT/UPDATE на последовательности у `app_rw`, проверка `has_*` = false; `default_transaction_read_only=on` — только дополнительный предохранитель, не fence) + остановка всех старых API/tusd/hooks/workers/scanner/recovery/preview + quiescence (роль/ownership/членство/гранты проверены; runtime не имеет `app_migrator`) + одна migration tx с `LOCK TABLE files, folders IN ACCESS EXCLUSIVE MODE` (блокирует конкурентный INSERT/UPDATE/DELETE до commit) + backfill всех legacy `false` + повторный ACL-revoke после DDL/грантов (включая новую `trash_batches`/последовательности) + проверка `scan_history_verified=true=0` и count `files` до commit; держать ACL fence/maintenance до полного rollout новой версии/readiness, затем точное восстановление ACL из снимка и resume. `DEFAULT true` не является доказательством истории: он допустим только для строк новой версии после полного rollout; старый writer после backfill/rollback не запускается; rollback/abort никогда не выставляет legacy `true`; общий rollback UPDATE_MANAGEMENT §6 заменён §6.1 для 0004/0005. Migration 0004 (или 0005, если 0004 уже применена) требует отдельного согласования;
- замена `uq_folders_owner_parent_name` на partial unique `ux_folders_active_name (owner_id,parent_id,name) NULLS NOT DISTINCT WHERE trashed_at IS NULL AND deleted_at IS NULL`; индексы для list/trash/restore (`ix_files_owner_folder_status_created`, `ix_files_trash_batch`, `ix_folders_trash_batch`, `ix_folders_owner_trashed`, `ix_folders_owner_parent_trashed`, `ix_upload_sessions_folder_active`);
- DB trigger `folders_no_cycle` (row-lock traversal, без advisory/recursive CTE; основной инвариант обеспечивается сервисным `pg_advisory_xact_lock` per-owner до чтения дерева);
- purge файла: `files.object_id=NULL` (разрыв FK перед GC), `refs.decref` ровно один раз, `status=deleted`, история (`sha256/name/folder_id/...`) сохраняется, **включая `infected_at`, `scan_history_verified=false`, `trashed_at`, `deleted_at`, `trash_batch_id` (маркеры и batch-id никогда не сбрасываются)**; purge разрешён для trashed/release_blocked; физическое удаление folder-строк не выполняется (tombstone).
- **Folder batch restore — точная выборка (без изменения схемы):** restorable-папки `folders.deleted_at IS NULL AND folders.trashed_at IS NOT NULL AND folders.trash_batch_id = B` (обход только по ним от root); restorable-файлы `files.status='trashed' AND files.deleted_at IS NULL AND files.trash_batch_id = B AND files.folder_id IN (restorable folders)`. **Purged `files.status='deleted'` с сохранённым `trash_batch_id`, tombstone `folders.deleted_at IS NOT NULL` с сохранённым `trash_batch_id` и их потомки не выбираются:** не переводятся в active/ready, не получают `ref_count`, `deleted_at`/`trashed_at`/`trash_batch_id` и маркеры не меняются, CHECK `folders.deleted_at IS NULL OR trashed_at IS NOT NULL` сохраняется (tombstone никогда не получает `trashed_at=NULL`), допустимые объекты не блокируются. Проверки `release_blocked`/object/name — только для выбранных restorable; любая ошибка выбранного → атомарный rollback (409/410) без частичных изменений. Другие/вложенные batch не меняются. Подробно — architecture §6.2/§12.7/§21.4.
- Семантика active folder purge: наличие любых дочерних строк (включая `deleted`/tombstone) → 409 — сознательное следствие сохранения FK/истории; физическое удаление исторических записей в Stage 5.4 не выполняется (обход trash→DELETE; альтернатива — proposed/open D-049-O4).

### 3.7 upload_sessions

```sql
CREATE TABLE upload_sessions (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),  -- = tus upload id
    user_id     uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    file_name   text NOT NULL,
    declared_size bigint,
    offset      bigint NOT NULL DEFAULT 0,
    status      text NOT NULL DEFAULT 'active',    -- active | finished | cancelled | expired
                -- CHECK ck_upload_sessions_status (миграция 0002, этап 4/D-044):
                -- status IN ('active','finished','cancelled','expired')
    folder_id   uuid REFERENCES folders(id),
    sha256      char(64),                          -- заполняется post-finish
    file_id     uuid REFERENCES files(id),
    created_at  timestamptz NOT NULL DEFAULT now(),
    expires_at  timestamptz NOT NULL,              -- now() + interval '24 hours'
    finished_at timestamptz
);
CREATE INDEX ix_upload_active ON upload_sessions(status, expires_at);
```

Создаётся pre-create hook tusd, обновляется post-finish/post-terminate hooks. Незавершённые сессии истекают через 24 ч; staging-файлы чистит Recovery Manager.

### 3.8 jobs

```sql
CREATE TABLE jobs (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id        uuid NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    parent_id       uuid REFERENCES jobs(id) ON DELETE RESTRICT,   -- batch parent
    type            job_type NOT NULL,
    family          job_family NOT NULL,
    status          job_status NOT NULL DEFAULT 'queued',
    priority        smallint NOT NULL DEFAULT 5 CHECK (priority BETWEEN 0 AND 9), -- 9 = высший
    idempotency_key text,
    params          jsonb NOT NULL DEFAULT '{}',   -- target_format, options, batch policy
    profile         quality_profile,               -- для convert
    plan            jsonb,                         -- ConversionPlan: plugin, steps, resource class
    progress        smallint NOT NULL DEFAULT 0 CHECK (progress BETWEEN 0 AND 100),
    stage           text,                          -- текущий шаг конвейера (человекочитаемо)
    attempts        smallint NOT NULL DEFAULT 0,
    max_attempts    smallint NOT NULL DEFAULT 3,
    next_retry_at   timestamptz,
    lease_owner     text,                          -- worker hostname/pid
    lease_expires_at timestamptz,
    heartbeat_at    timestamptz,
    celery_task_id  uuid,
    error           jsonb,                         -- {code, message, details, retryable}
    quality_report  jsonb,                         -- QualityReport (QUALITY_ASSURANCE.md §6)
    quality_verdict quality_verdict,
    cancel_requested_at timestamptz,
    created_at      timestamptz NOT NULL DEFAULT now(),
    updated_at      timestamptz NOT NULL DEFAULT now(),
    started_at      timestamptz,
    finished_at     timestamptz,
    UNIQUE (owner_id, idempotency_key)
);
CREATE INDEX ix_jobs_owner_created ON jobs(owner_id, created_at DESC);
CREATE INDEX ix_jobs_status ON jobs(status, family, priority DESC, created_at);
CREATE INDEX ix_jobs_lease ON jobs(lease_expires_at) WHERE status IN ('processing', 'validating');
CREATE INDEX ix_jobs_parent ON jobs(parent_id) WHERE parent_id IS NOT NULL;
CREATE INDEX ix_jobs_retry ON jobs(next_retry_at) WHERE status = 'retrying';
CREATE INDEX ix_jobs_dispatch ON jobs(status, family) WHERE status = 'queued';
```

- State machine и переходы — TASK_QUEUE.md §3. Прямой UPDATE статуса вне Job Manager запрещён (архитектурное правило; сервисный слой + code review).
- `idempotency_key` уникален в рамках владельца; повторный POST с тем же ключом возвращает существующую задачу (200 вместо 202).
- Batch: parent `type=batch`, дети `type=convert` с `parent_id`; статус parent вычисляется из детей (TASK_QUEUE.md §8).
- **Ограничение создания (без изменения схемы):** jobs/`job_inputs` создаются только Job Manager в одной транзакции после проверки `processing_allowed = (status='ready' AND infected_at IS NULL AND scan_history_verified=true)` всех входов (single и каждый элемент batch) под блокировками; blocked → 409 `release_blocked`, полный rollback (ни job, ни `job_inputs`, ни outbox). Прямых DB-constraint на это нет (динамическое состояние `files`); контроль — сервис + Worker gates `TASK_QUEUE.md` §3.1/§3.2. Новых колонок/таблиц не требуется. **Блокировки Job Manager/Worker (lock order, Вариант A — token в `job_attempts`):** `J(jobs rows FOR UPDATE, ordered job_id) → A(job_attempts текущая попытка FOR UPDATE, ordered job_id, attempt_no) → F(folder-tree xact) → S → R → X(files) → Q → H → O → G`; job-scoped tx берут J первым, A после J (операции с текущей попыткой/token/lease), F до чтения folders/files; job-only операции (heartbeat/recovery/cancel/закрытие attempt) — J→A (если текущая A есть); multi-job — все J ordered job_id, затем все текущие A ordered job_id/attempt_no. **Текущая попытка:** `SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a`; токен — `job_attempts.lease_token` (не `jobs.lease_token`: такой колонки нет и миграция не требуется); `jobs.lease_owner/lease_expires_at/heartbeat_at` — текущие lease-метаданные. Gate 2: `J FOR UPDATE` → `A FOR UPDATE` текущей попытки → проверить `status='processing'`, `a.lease_token=:token`, `a.worker_id=:worker_id`, `a.finished_at IS NULL`, `jobs.lease_owner`, `lease_expires_at > clock_timestamp()` (после lock и повторно перед open) → F→X→H→O → только open fd/hardlink под locks (не copy/read) → commit/release. Heartbeat/Recovery/Gate 1/3/закрытие attempt: J→A, проверка/обновление под lock; heartbeat не продлевает истёкший lease и обновляет только lease-поля `jobs` условным UPDATE с EXISTS на текущую A (без `jobs.lease_token`). **Case A** (действующий lease/current A + blocked) → `failed release_blocked`, закрыть A; **Case B** (stale/expired/attempt_no/token сменился/A закрыта/status другой) → никаких изменений jobs/job_attempts/error/events/outbox, rollback/no-op. Recovery/lease sweep ждёт короткий J/A lock, перечитывает lease/A под lock, закрывает A при worker_lost; старый Worker не может изменить A новой попытки.

### 3.9 job_inputs / job_outputs

```sql
CREATE TABLE job_inputs (
    job_id   uuid NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    file_id  uuid NOT NULL REFERENCES files(id) ON DELETE RESTRICT,
    ordinal  smallint NOT NULL DEFAULT 0,
    PRIMARY KEY (job_id, file_id)
);
CREATE TABLE job_outputs (
    job_id    uuid NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    file_id   uuid NOT NULL REFERENCES files(id) ON DELETE RESTRICT,
    ordinal   smallint NOT NULL DEFAULT 0,
    role      text NOT NULL DEFAULT 'result',      -- result | sidecar | report
    PRIMARY KEY (job_id, file_id)
);
```

Результаты — новые файлы/объекты; входные файлы неизменяемы (инвариант 3 PROJECT.md). `job_inputs` — только ссылки (не снимок состояния): строки создаются только Job Manager в одной tx с `jobs` после `processing_allowed` gate и после создания не изменяются; Worker перечитывает актуальные `files`/`objects` под locks (Gate 1/2/3: `J FOR UPDATE` → `A FOR UPDATE` текущей попытки `job_attempts(a.attempt_no = j.attempts, finished_at IS NULL)` → проверка `a.lease_token`/`a.worker_id`/`jobs.lease_expires_at > clock_timestamp()`) и не читает объект напрямую из `objects/quarantine`; Gate 2 держит locks только до open fd/hardlink, не на copy. `jobs.error` при **действующем lease + blocked (Case A)** содержит `{"code":"release_blocked","retryable":false,...}`; статус `failed`; stale Worker (Case B) не меняет `jobs`/`job_attempts`/events/outbox. Новых статусов/схемы нет.

### 3.10 job_attempts

```sql
CREATE TABLE job_attempts (
    id          bigserial PRIMARY KEY,
    job_id      uuid NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    attempt_no  smallint NOT NULL,
    worker_id   text NOT NULL,
    lease_token uuid NOT NULL,
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    status      job_status,
    error       jsonb,
    duration_ms integer,
    UNIQUE (job_id, attempt_no)
);
```

История попыток для диагностики и Recovery (worker_lost). Retention 180 дней.

**Текущая попытка и `lease_token` (Вариант A, без изменения схемы):** `jobs.attempts` — монотонный указатель на текущую попытку (увеличивается только при захвате lease под `J FOR UPDATE`); текущая строка A — `SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a`; уникальность `(job_id, attempt_no)` (`uq_job_attempts_job_attempt_no`) гарантирует не более одной строки на номер. **Источник истины `lease_token` — `job_attempts.lease_token` текущей попытки**; колонки `jobs.lease_token` нет и не добавляется. При захвате в одной tx: `jobs.status='validating'`, `attempts=attempts+1`, `lease_owner`, `lease_expires_at`, `heartbeat_at`, `started_at`; `INSERT INTO job_attempts(job_id, attempt_no, worker_id, lease_token, started_at, status) VALUES (:job_id, :returned_attempts, :worker_id, gen_random_uuid(), clock_timestamp(), 'validating')` (`:returned_attempts` — значение attempts из RETURNING захвата). Все операции с текущей попыткой/lease (Gate 1/2/3, heartbeat, recovery, закрытие attempt) берут `J FOR UPDATE` → `A FOR UPDATE`; stale Worker (другой `attempt_no`/token, закрытая/отсутствующая A, истёкший lease) не меняет `jobs`/`job_attempts`/events/outbox; UPDATE `job_attempts` адресуются только к locked current A (`id/attempt_no/lease_token`). При retry/backoff token/attempt не меняются до следующего захвата; `jobs.lease_token` в SQL запрещён. Retention/схема/миграция не меняются.

### 3.11 events (Outbox + история)

```sql
CREATE TABLE events (
    seq           bigserial PRIMARY KEY,           -- монотонный порядок для after_seq
    id            uuid NOT NULL UNIQUE DEFAULT gen_random_uuid(),
    type          text NOT NULL,                   -- job.status_changed, file.ready, ...
    schema_version smallint NOT NULL DEFAULT 1,
    aggregate_type text NOT NULL,                  -- job | file | batch | plugin | system | backup
    aggregate_id  uuid,
    user_id       uuid REFERENCES users(id),       -- NULL = системное (admin-канал)
    payload       jsonb NOT NULL DEFAULT '{}',
    created_at    timestamptz NOT NULL DEFAULT now(),
    published_at  timestamptz                      -- NULL = outbox pending
);
CREATE INDEX ix_events_outbox ON events(seq) WHERE published_at IS NULL;
CREATE INDEX ix_events_aggregate ON events(aggregate_type, aggregate_id, seq);
CREATE INDEX ix_events_user ON events(user_id, seq);
CREATE INDEX ix_events_created ON events(created_at);
```

- **Одна транзакция**: изменение сущности + INSERT events (D-002). Relay читает `WHERE published_at IS NULL ORDER BY seq FOR UPDATE SKIP LOCKED LIMIT 100`, публикует в Redis, ставит `published_at`.
- Конверт и таксономия событий — API_SPECIFICATION.md §7, TASK_QUEUE.md §9.
- Retention: 365 дней по умолчанию; старше — архивируется в бэкап и удаляется maintenance-задачей (долговременная история сохраняется в архивах).
- Таблица append-only: приложение не делает UPDATE кроме `published_at`; DELETE только retention-задачей.

**Фактические права app_rw на events (review 2026-12-21, миграция 0001):** SELECT, INSERT на таблицу; UPDATE — только на колонку `published_at` (column-level grant; табличный UPDATE отозван, иначе он переопределяет колонковый); DELETE отозван. Retention-удаление — отдельный механизм своего этапа. Проверено интеграционными тестами (INSERT/SELECT/UPDATE published_at разрешены; UPDATE type/payload и DELETE запрещены) и каталожными проверками `has_table_privilege`/`has_column_privilege`.

### 3.12 notifications

```sql
CREATE TABLE notifications (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id    uuid NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    type       text NOT NULL,                      -- job_done | job_failed | batch_done | quarantine_detected | resource_alert | backup_failed | update_available | plugin_error
    severity   text NOT NULL DEFAULT 'info',       -- info | success | warning | error
    title      text NOT NULL,
    body       text,
    payload    jsonb NOT NULL DEFAULT '{}',        -- ссылки: job_id, file_id, ...
    source_event_seq bigint REFERENCES events(seq),
    read_at    timestamptz,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_notifications_user ON notifications(user_id, created_at DESC);
CREATE INDEX ix_notifications_unread ON notifications(user_id) WHERE read_at IS NULL;
```

Создаются только Event Manager-потребителями доменных событий. Retention 90 дней (прочитанные — 30).

### 3.13 audit_log

```sql
CREATE TABLE audit_log (
    id          bigserial PRIMARY KEY,
    actor_id    uuid,                              -- NULL = система
    actor_type  text NOT NULL,                     -- user | api_key | system
    action      text NOT NULL,                     -- auth.login, file.trash, plugin.activate, settings.update, ...
    target_type text,
    target_id   uuid,
    result      text NOT NULL DEFAULT 'success',   -- success | denied | error
    ip          inet,
    user_agent  text,
    request_id  uuid,
    payload     jsonb NOT NULL DEFAULT '{}',
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_audit_created ON audit_log(created_at);
CREATE INDEX ix_audit_actor ON audit_log(actor_id, created_at);
CREATE INDEX ix_audit_target ON audit_log(target_type, target_id);
```

Append-only: роль приложения `app_rw` не имеет UPDATE/DELETE на audit_log. Хранится бессрочно (архивируется бэкапами). Пишется в той же транзакции, что и действие, где возможно.

### 3.14 plugins / plugin_versions

```sql
CREATE TABLE plugins (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    name        text NOT NULL UNIQUE,              -- 'office-libreoffice', 'pdf-core', ...
    status      plugin_status NOT NULL DEFAULT 'installed',
    active_version_id uuid,                        -- FK ниже (deferrable)
    installed_by uuid REFERENCES users(id),
    created_at  timestamptz NOT NULL DEFAULT now(),
    updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE TABLE plugin_versions (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    plugin_id   uuid NOT NULL REFERENCES plugins(id) ON DELETE CASCADE,
    version     text NOT NULL,                     -- semver
    sdk_version text NOT NULL,                     -- совместимость SDK
    manifest    jsonb NOT NULL,                    -- валидированный манифест (PLUGIN_SDK.md §3)
    package_path text NOT NULL,                    -- путь пакета в plugin store
    sha256      char(64) NOT NULL,
    status      plugin_status NOT NULL DEFAULT 'installed',
    health      jsonb,                             -- последний canary/health результат
    installed_by uuid REFERENCES users(id),
    created_at  timestamptz NOT NULL DEFAULT now(),
    UNIQUE (plugin_id, version)
);
ALTER TABLE plugins ADD CONSTRAINT fk_active_version
    FOREIGN KEY (active_version_id) REFERENCES plugin_versions(id) DEFERRABLE INITIALLY DEFERRED;
```

Rollback плагина = переключение `active_version_id` на предыдущую проверенную версию (UPDATE_MANAGEMENT.md §5).

### 3.15 resource_samples

```sql
CREATE TABLE resource_samples (
    id          bigserial PRIMARY KEY,
    ts          timestamptz NOT NULL DEFAULT now(),
    cpu_pct     real,
    load1       real,
    mem_used    bigint,
    mem_total   bigint,
    swap_used   bigint,
    disk_used   bigint,
    disk_total  bigint,
    psi_cpu_some real, psi_cpu_full real,
    psi_mem_some real, psi_mem_full real,
    psi_io_some  real, psi_io_full  real,
    queue_depths jsonb NOT NULL DEFAULT '{}',      -- {office: n, pdf: n, ...}
    active_jobs  jsonb NOT NULL DEFAULT '{}',      -- {family: {running, concurrency, limit}}
    admission    jsonb                             -- текущие решения/паузы
);
CREATE INDEX ix_samples_ts ON resource_samples(ts);
```

Периодический sample каждые `resources.monitor_interval_s` (default 5 с, maintenance). Payload jsonb расширен для Adaptive Resource Management (D-042): discovered/available/budget/actual/ceilings/mode/pressure/reason. Retention: raw 7 дней; часовые агрегаты — отдельная таблица `resource_samples_hourly` (та же структура + bucket), 90 дней. Агрегация — maintenance-задача. Партиционирование по месяцам — путь оптимизации при росте (не в v1).

Дополнительные таблицы (D-042):
- `resource_budget_history` (id bigserial, ts, mode, budget jsonb, reason text, confidence real) — история изменения динамического бюджета; retention 90 дней.
- `resource_usage_stats` (family, window_start, window_end, peak_ram_bytes, p95_ram_bytes, cpu_time_ms, io_bytes, duration_p95_ms, oom_count, admission_reject_reasons jsonb) — статистика потребления по семействам для прогнозов; агрегация maintenance-задачей.

### 3.16 settings

```sql
CREATE TABLE settings (
    key        text PRIMARY KEY,                   -- 'resources.mode', 'resources.per_job.office.ram_max_bytes', 'resources.ceiling.memory_bytes', 'security.clamav.mode', ...
    value      jsonb NOT NULL,
    updated_by uuid REFERENCES users(id),
    updated_at timestamptz NOT NULL DEFAULT now()
);
```

Runtime-конфигурация: БД — источник истины, переменные окружения — defaults первого старта. Изменение — admin API + аудит + событие `system.settings_changed`. Кэш в памяти API/Worker с инвалидацией по событию (Redis pub/sub — только транспорт).

### 3.17 backups

```sql
CREATE TABLE backups (
    id          uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    kind        backup_kind NOT NULL,
    status      backup_status NOT NULL DEFAULT 'running',
    path        text NOT NULL,                     -- backups/daily/2026-12-14/
    size_bytes  bigint,
    manifest    jsonb,                             -- список файлов + sha256 + метки WAL
    db_lsn      pg_lsn,                            -- точка консистентности БД
    started_at  timestamptz NOT NULL DEFAULT now(),
    finished_at timestamptz,
    verified_at timestamptz,
    error       jsonb,
    created_by  uuid REFERENCES users(id)          -- NULL = scheduler
);
CREATE INDEX ix_backups_kind ON backups(kind, started_at DESC);
```

## 4. Роли БД и права

| Роль | Права |
|------|-------|
| `app_rw` | SELECT/INSERT/UPDATE/DELETE на доменных таблицах; **без UPDATE/DELETE на audit_log**; без DDL |
| `app_migrator` | владелец доменных объектов, DDL+DML для Alembic; используется только migration job/оператором, не runtime |
| `app_ro` | SELECT для мониторинга/диагностики |
| `backup` | pg_dump + чтение WAL-архива |

Пароли ролей — секреты развёртывания (DEPLOYMENT.md §5). Подключение API — пул psycopg (async), Worker — sync-пул; размеры пулов учитываются в резерве RAM PostgreSQL.

**Фактический механизм этапа 2 (2026-12-21):**
- Bootstrap ролей — `deploy/scripts/db-roles.sh` от имени администратора БД (postgres) через `compose exec`; идемпотентен; пароли читаются из файлов `/run/secrets/*_password` внутри контейнера (не в argv/SQL-файлах); все роли `LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE`; `app_migrator` получает `USAGE, CREATE ON SCHEMA public`, runtime-роли — только `USAGE` (без DDL).
- Гранты на существующие объекты применяются **внутри миграции** (владелец — app_migrator): `app_rw` — SELECT/INSERT/UPDATE/DELETE на доменных таблицах + USAGE/SELECT на последовательностях, **без UPDATE/DELETE на audit_log**; `app_ro`/`backup` — SELECT (+SELECT на последовательностях для pg_dump).
- `ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator` задаёт права на будущие таблицы; исключение audit_log для будущих аудит-подобных таблиц должно повторяться в их миграциях явно.
- Alembic выполняется только как `app_migrator` (`make migrate`), никогда как postgres; проверка реальных прав каждой роли — `tests/db/test_roles.py` (подключением под каждой ролью).

**Принудительный write fence для stop-the-world migration 0004/0005 (architecture §19.3, UPDATE_MANAGEMENT §4.1):**
- **`default_transaction_read_only=on` не является fence** (пользователь может сбросить его в сессии); он допускается только как дополнительный предохранитель. Принудительный барьер — **отзыв ACL-привилегий у runtime-роли `app_rw`** на уровне PostgreSQL: `REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA public FROM app_rw`; `REVOKE USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public FROM app_rw`; отдельно отозвать **column-level** DML-гранты (например `events.UPDATE(published_at)` — табличный REVOKE их не покрывает) и `EXECUTE` у write-capable `SECURITY DEFINER` функций (или abort, если такой обход есть); проверить отсутствие DML у `PUBLIC`/иных наследуемых ролей. Fence выполняется владельцем/DBA (`postgres` или владелец `app_migrator`), не runtime; после `REVOKE` завершить все `app_rw`-сессии (`pg_terminate_backend`) и проверить новым подключением `app_rw`: `SET default_transaction_read_only=off; INSERT/UPDATE/DELETE/TRUNCATE` и `nextval` → `42501 permission denied`; `SET ROLE app_migrator`/`SET SESSION AUTHORIZATION`/`ALTER ROLE app_rw` → отказ.
- **Проверка обхода/ownership до и после fence:** runtime-роли `LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS`; `app_rw` не владеет таблицами/последовательностями/функциями/схемой (`pg_class.relowner`, `pg_proc.proowner`, `pg_namespace.nspowner`), не член `app_migrator`/владельца/pg_* ролей (`pg_auth_members`, `pg_has_role('app_rw','app_migrator','MEMBER')` = false), не имеет DML через `PUBLIC`/наследование, не может `SET ROLE app_migrator`; `app_migrator` — только migration job/оператор (у runtime-сервисов нет `DP_DB_MIGRATOR_*`/секрета `app_migrator_password`; текущее монтирование в compose api — обязательный preflight-дефект, удалить/ротировать до fence); проверить `has_table_privilege`/`has_column_privilege`/`has_sequence_privilege`/`has_function_privilege` = false для DML-объектов у `app_rw`; любое нарушение → abort до миграции. `app_migrator` сохраняет DDL/DML и применяет 0004/0005.
- **Новые объекты migration:** `CREATE TABLE trash_batches`/последовательности и `ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator` могут автоматически/явно выдать DML `app_rw` — **в той же migration tx после DDL/грантов** повторно выполнить ACL-revoke (включая новые таблицы/колонки/последовательности) до commit; зафиксировать intended post-migration ACL для точного восстановления после readiness; без этого abort.
- **Readiness-only:** новая версия на этапе rollout/readiness работает под `app_rw` с SELECT/USAGE schema (DML отсутствует); любая попытка записи на старте → `42501`, не маскируется/не требует временных грантов. Восстановление DML-грантов `app_rw` — только после полного rollout и readiness всех API/Worker/hooks/scanner/scheduler: точно по intended ACL snapshot (доменные таблицы включая `trash_batches` — SELECT/INSERT/UPDATE/DELETE; `audit_log` без UPDATE/DELETE; `events` без DELETE и только column-level `UPDATE(published_at)`; последовательности USAGE/SELECT/UPDATE; `app_ro`/`backup` — только SELECT; без DDL/ownership/членства/лишних грантов); проверить `has_*` соответствует снимку; ошибка/частичный grant → fence остаётся, resume запрещён. Только затем `ALTER ROLE app_rw RESET default_transaction_read_only` (если использовался) + снятие maintenance/ingress/resume.
- **Rollback:** общий rollback (§ `UPDATE_MANAGEMENT §6`) не применяется к 0004/0005; см. §6.1 — старая версия с write privileges не запускается; downgrade/restore backup под сохранённым maintenance+ACL-fence и только как подготовка к повторному deployment новой версии; никогда не выставлять legacy `scan_history_verified=true`.

## 5. Индексы и производительность (сводка)

- Горячие запросы: список файлов владельца (keyset по created_at), список задач по статусу/семейству, outbox pending, lease sweep, notifications unread, events after_seq. Все покрыты индексами выше.
- Keyset-пагинация (`cursor`) вместо OFFSET для больших списков (API_SPECIFICATION.md §4).
- `jobs` и `events` — самые растущие таблицы; retention-задачи обязательны (этап 20).
- VACUUM/ANALYZE — autovacuum с тюнингом для events/jobs (этап 22).
- Транзакции короткие; длинные операции (конвертация) никогда не держат транзакцию открытой — только атомарные переходы состояния.

## 6. Миграции (Alembic)

**Исключение для migration 0004/0005 File Manager (D-048/D-049-O3):** обычный expand/contract + rolling rollout недостаточны; применение только по stop-the-world runbook `UPDATE_MANAGEMENT §4.1` / architecture §19.3 с принудительным ACL write fence (REVOKE DML у `app_rw`), `LOCK TABLE files, folders IN ACCESS EXCLUSIVE MODE`, backfill `scan_history_verified=false` всех legacy, проверкой `true=0`/count, rollout новой версии в paused/readiness-only, readiness и точным восстановлением ACL; `DEFAULT true` не доказательство. Применение и rollback — только с отдельного согласования владельца; общий rollback §6 неприменим (§6.1).

Правила (обязательны, AGENTS.md):

1. Одна линейная история, один head; имя ревизии осмысленное (`0007_jobs_lease`).
2. **Expand/contract**: добавление nullable-колонки/таблицы → backfill → переключение кода → удаление старого отдельной миграцией после подтверждения. Запрещены разрушительные миграции без бэкапа и явного подтверждения.
3. Каждая миграция проверяется: `upgrade head` на чистой БД + `upgrade` с предыдущей версии на копии production-данных + `downgrade` (где обратимо) — в CI (TESTING.md §6).
4. `ALTER TYPE ... ADD VALUE` для новых статусов — только expand; удаление значений enum запрещено без contract-процедуры.
5. Миграции выполняются Update Manager до rollout нового кода; код совместим с N-1 схемой на время rollout.
6. Данные миграций (backfill) — батчами, без длительных блокировок; индекс — `CREATE INDEX CONCURRENTLY` вне транзакции где нужно.

## 7. Retention и очистка (сводка)

| Данные | Политика по умолчанию | Механизм |
|--------|----------------------|----------|
| files trashed | 30 дней → purge | retention-задача (явное основание: согласованная политика) |
| objects ref_count=0 | grace 7 дней → удаление FS + строки | GC mark-and-sweep |
| upload_sessions expired | 24 ч → отмена + очистка staging | Recovery orphan_cleanup |
| work/<job_id> | сразу после завершения задачи; осиротевшие > 24 ч | Worker cleanup + sweep |
| events | 365 дней → архив в бэкап, затем удаление | retention-задача |
| job_attempts | 180 дней | retention |
| notifications | 90 дней (прочитанные 30) | retention |
| resource_samples raw | 7 дней; hourly 90 дней | aggregate + retention |
| resource_budget_history | 90 дней | retention (D-042) |
| resource_usage_stats | скользящее окно агрегации (напр. 30 дней) | aggregate + retention (D-042) |
| audit_log | бессрочно, архивация бэкапами | — |
| backups | 7 daily / 4 weekly / 6 monthly | Backup Manager retention |
| WAL archive | до последнего полного бэкапа + запас | Backup Manager |

Все удаления логируются в аудит и сопровождаются событиями. Удаление пользовательских данных вне этих политик — только явной командой пользователя (AGENTS.md).

## 8. Seed / bootstrap

1. Bootstrap ролей: `make db-roles` (от администратора БД, §4).
2. Миграции `upgrade head`: `make migrate` (как app_migrator; отдельная команда, не при старте API).
3. CLI `bootstrap-admin`: создаёт первого admin (имя/пароль из secret-файла, env или интерактивно; пароль — Argon2id m=65536/t=3/p=4), идемпотентно, с верификацией после создания. Рекомендуемый источник пароля — `deploy/secrets/bootstrap_admin_password` (chmod 600, gitignored; `make bootstrap-admin` монтирует его в контейнер как secret). CLI создан на этапе 2; интеграция с auth — этап 5 (§3.1).
4. Defaults settings: `make seed-settings` — идемпотентно (`ON CONFLICT DO NOTHING`, изменённые админом значения не сбрасываются). Фактический состав ключей (этап 2, значения из действующих документов): `resources.mode=adaptive`; `resources.ceiling.*=null` (auto); `resources.reserve.memory.{pct=10,floor_bytes=1GiB}`; `resources.admission.{disk_min_free_gb=20,disk_min_free_pct=10,queue_depth_cap=500}`; `resources.pressure.{io,cpu,memory}.{some,full}` (RESOURCE §13); `resources.per_job.<family>.{ram_max_bytes,cpu_cores,timeout_soft,timeout_hard,max_input_bytes,nproc=64,fsize_max_bytes=10GiB}` (RESOURCE §3/§4); `resources.per_worker.<family>.{memory_max_bytes=null,cpu_quota=null,pids=512,concurrency_cap=null}`; `resources.{dynamic_concurrency=true,monitor_interval_s=5,recovery_hysteresis_s=300,manual_pause=false,fallback.min_budget_bytes=512MiB,isolation.mode=auto}`; `security.clamav.mode=required`; `security.verapdf.enabled=true`; `quota.user_bytes=null` (STORAGE.md); `qa.*` (QUALITY_ASSURANCE §7: dpi=150, max_pages=5, thresholds, ocr.confidence, fonts.archival_require_embedded, pdfa.verapdf_enabled, timeout_fraction=0.2, diff_retention_days=30); `retention.*` (§7 настоящей таблицы); `backup.offsite.{required=true,repository=null}` (D-041; адрес репозитория — параметр развёртывания этапа 22). Retention-задачи не выполняются на этапе 2 — только хранение настроек.
5. Регистрация встроенных плагинов из `plugins/` (версии запиннены; активация — явная, этап 10+).
6. Проверка каталогов хранилища и прав: `make check-storage` / readiness `filesystem`-проверка (этап 2 — наличие/доступность; полноценный Storage Manager — этап 3).

## 9. Целостность и защита от потери данных

- `synchronous_commit=on`, `full_page_writes=on`, WAL-архивирование (`archive_mode=on`, `archive_timeout=300`) в `backups/wal` (RECOVERY.md, BACKUP_RESTORE.md).
- FK RESTRICT против каскадного удаления пользовательских данных.
- Уникальные ограничения идемпотентности (idempotency_key, sha256, token_hash).
- Транзакционные переходы задач с оптимистичной блокировкой (`UPDATE ... WHERE status=<ожидаемый> RETURNING`); конфликт ⇒ повторное чтение, не слепая перезапись.
- Периодический integrity_audit: FS ↔ objects ↔ files ↔ ref_count (RECOVERY.md §7).
