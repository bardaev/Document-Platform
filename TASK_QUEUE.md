# TASK_QUEUE.md — Система задач и событий

Версия: 1.0 (ЭТАП 0). Принципы: Reliability-first, Recoverable. PostgreSQL — источник истины состояния задач; Redis — только broker/транспорт.

---

## 1. Топология

- **Celery 5**, broker — Redis (отдельная логическая БД, `maxmemory-policy noeviction`), result backend **не используется** для истины: статусы и результаты — в PostgreSQL.
- Очереди (семейства): `office`, `pdf`, `ocr`, `image`, `text`, `maintenance`. Каждое семейство — отдельный Worker-контейнер с защитными потолками; фактическая параллельность динамическая (Adaptive Resource Management, RESOURCE_MANAGEMENT.md §3/§6/§8).
- `scheduler` (Celery Beat) — расписания: lease sweep (30 с), resource sample (5 с), retry dispatch (10 с), retention/GC/backup/aggregates (по cron). Beat-задачи — тонкие триггеры maintenance-задач в очереди `maintenance`.
- Конфигурация Celery (иллюстративно, этап 6):

```python
task_acks_late = True                 # подтверждение после выполнения
task_reject_on_worker_lost = True     # смерть Worker ⇒ сообщение вернётся
worker_prefetch_multiplier = 1        # не захватывать лишнее
task_time_limit / task_soft_time_limit  # per-family (см. PROJECT.md §7)
broker_transport_options = {"visibility_timeout": 21600}  # 6 ч > max hard timeout (OCR 3600 с)
task_default_queue = "maintenance"
task_routes = {...}                   # по job.family
```

- Сериализация сообщений: JSON; в сообщении только `job_id` (+ `attempt_hint`), всё состояние читается из БД. Секреты в сообщения не кладутся.

## 2. Диспетчеризация через Outbox (ключевое решение D-002/D-027)

Запрещено: вызывать `celery.send_task/.delay` внутри HTTP-обработчика до коммита транзакции БД (риск «задача в брокере есть, строки нет» и наоборот).

Правильный поток:

1. Транзакция PostgreSQL: проверка допуска **всех** входов (`processing_allowed`, §3.1) под блокировками → `INSERT jobs(...)` + `INSERT job_inputs` + `INSERT events(type='job.dispatch', published_at=NULL)` — **одна транзакция**. Для batch — parent + все дети + все `job_inputs` + outbox в одной транзакции после проверки каждого элемента; любая blocked-ссылка/ошибка → полный rollback (409 `release_blocked`, ничего не создано).
2. Event Relay (asyncio-задача в `api`, advisory lock для будущей multi-instance) читает unpublished события `FOR UPDATE SKIP LOCKED`, публикует в Redis pub/sub и помечает `published_at`.
3. Для `job.dispatch` Relay передаёт событие **Resource Scheduler**: Scheduler проверяет effective concurrency семейства и admission, затем ставит Celery-задачу (`send_task(job_id)`) и записывает `jobs.celery_task_id`. Если семейство на паузе/лимите — событие остаётся в pending-состоянии dispatch (отдельный флаг `dispatched_at` в payload events или строка dispatch-очереди в БД; реализация: `events.payload.dispatched_at` + повторный проход).
4. Потеря Redis/сообщения: Recovery Manager периодически ищет `queued`-задачи без прогресса дольше `dispatch_timeout` (5 мин) и повторно диспетчеризует (идемпотентно, §4).

Гарантия: задача не потеряется, пока жив PostgreSQL; брокер — заменяемый транспорт.

## 3. State machine задач

Статусы (фиксированы требованием): `queued, validating, processing, succeeded, failed, cancel_requested, cancelled, retrying`.

```mermaid
stateDiagram-v2
    [*] --> queued
    queued --> validating: worker acquire_lease
    queued --> cancel_requested: cancel API
    validating --> processing: вход валиден
    validating --> failed: validation/unsupported/release_blocked (без повтора)
    validating --> cancel_requested: cancel API
    processing --> succeeded: результат + QA verdict != fail
    processing --> failed: permanent/quality_failed/release_blocked (Gate 2/3, без повтора)
    processing --> retrying: transient/resource ошибка, attempts < max
    processing --> cancel_requested: cancel API
    retrying --> queued: next_retry_at наступил (backoff)
    retrying --> cancel_requested: cancel API
    cancel_requested --> cancelled: worker подтвердил остановку / sweep
    failed --> queued: ручной retry API (новая попытка; только если все входы processing_allowed)
    cancelled --> queued: ручной retry API (только если все входы processing_allowed)
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
```

Таблица переходов (кто, условие, побочные эффекты — все в одной транзакции с outbox-событием `job.status_changed`):

| Из | В | Инициатор | Условие/эффект |
|----|---|-----------|----------------|
| queued | validating | Worker | В одной tx: `UPDATE jobs SET status='validating', attempts=attempts+1, lease_owner=:worker_id, lease_expires_at=clock_timestamp()+interval '60 seconds', heartbeat_at=clock_timestamp(), started_at=COALESCE(started_at, clock_timestamp()), updated_at=clock_timestamp() WHERE id=:job_id AND status='queued' RETURNING attempts;` затем `INSERT INTO job_attempts(job_id, attempt_no, worker_id, lease_token, started_at, status) VALUES (:job_id, :returned_attempts, :worker_id, gen_random_uuid(), clock_timestamp(), 'validating') RETURNING id, lease_token;` (`:returned_attempts` — значение attempts из RETURNING; новая A; `jobs.lease_token` не существует); уникальность `(job_id,attempt_no)` |
| validating | processing | Worker | Gate 1: `J FOR UPDATE` → `A FOR UPDATE` текущей попытки (`a.attempt_no = j.attempts`, `finished_at IS NULL`) → проверить `status='validating'`, `a.lease_token`, `a.worker_id`, `jobs.lease_owner`, `lease_expires_at > clock_timestamp()` → `F` xact → `files FOR SHARE` (ordered): **все** `job_inputs` удовлетворяют `processing_allowed = (status='ready' AND infected_at IS NULL AND scan_history_verified=true)` (§3.1), owner/object_id/object row/sha/размер/формат/admission re-check; valid lease+blocked → `validating → failed` с `error.code='release_blocked'`, `retryable=false` (закрыть A в той же tx); stale → no-op без перехода/записей |
| validating | failed | Worker | ошибка валидации/unsupported/`release_blocked` (Gate 1: blocked/legacy/object/owner/format/admission); retryable=false; вход не читается, outputs нет |
| processing | succeeded | Worker | Gate 3: J→A FOR UPDATE, проверить lease/token/attempt, outputs promote + QA verdict pass/warn; закрыть A (finished_at, status succeeded) + jobs.finished_at в той же tx |
| processing | failed | Worker | permanent/quality_failed/`release_blocked` (Gate 2/3 Case A: действующий lease `J+A`, вход стал non-processing_allowed/object invalid/ошибка); error jsonb; при release_blocked retryable=false, outputs не публикуются; текущая попытка A закрывается (finished_at/status/error) в той же tx. **Case B stale/expired/lease сменён/status другой:** перехода нет, никаких записей job/attempts/events/outbox — только no-op |
| processing | retrying | Worker | Gate/финализация под J→A: закрыть текущую A (finished_at/status failed/error transient), `jobs.status='retrying'`, next_retry_at/backoff, очистить lease-поля jobs; следующая попытка создаст A при новом захвате (attempts+1) |
| retrying | queued | Scheduler | next_retry_at ≤ now; повторный dispatch |
| queued/validating/processing/retrying | cancel_requested | API | J FOR UPDATE: cancel_requested_at; для processing — сигнал Worker (A не меняется до подтверждения/свипа; Gate проверяет cancel_requested_at IS NULL) |
| cancel_requested | cancelled | Worker/Sweep | J→A FOR UPDATE (если открытая A есть): закрыть A (finished_at/status), очистить lease-поля jobs, `status='cancelled'`; subprocess остановлен, workdir очищен; для queued — немедленно sweep-ом (A может отсутствовать) |
| failed/cancelled | queued | API (retry) | явная команда пользователя; `POST /jobs/{id}/retry`: `J FOR UPDATE` (активная попытка отсутствует — закрыта) → `F` → `files FOR SHARE` проверяет `processing_allowed` всех `job_inputs`; blocked → **409 `release_blocked`** без перехода/outbox; иначе queued, attempts не сбрасывается, новый lease/token появится только при следующем захвате `queued→validating` (attempts+1, новая строка A) |
| processing/validating | retrying/failed | Recovery sweep | `J FOR UPDATE` → `A FOR UPDATE` текущей попытки (`a.attempt_no = j.attempts`, `finished_at IS NULL`) → перечитать `lease_expires_at` в jobs и `a.lease_token` под lock; lease истёк (worker_lost): закрыть A (`finished_at=clock_timestamp(), status='failed', error={"code":"worker_lost"}`), attempts<max → retrying, иначе failed, очистить lease-поля jobs; при актуальном lease/новом attempt строку не менять; ждёт короткий J/A lock Gate 2/3; следующий захват attempts+1/новая A; zombie не публикует outputs и не меняет job/attempts |

Инварианты:

- Переходы выполняет **только Job Manager** (сервисный слой), атомарным `UPDATE ... WHERE status=<ожидаемый> RETURNING`; 0 строк ⇒ конфликт, повторное чтение.
- Терминальные статусы неизменяемы, кроме явного ручного retry (failed/cancelled → queued).
- Каждый переход пишет `events(job.status_changed)` в той же транзакции; `job.progress` — отдельное событие с троттлингом ≤1/с.
- `succeeded` возможен только с записанными outputs и Quality Report (verdict pass или warn; fail ⇒ failed).
- **Заблокированный вход:** `processing_allowed=false` (включая legacy `ready` с `scan_history_verified=false` после 0004 и любой `infected_at IS NOT NULL`) никогда не читается Worker'ом и не приводит к outputs/files/`job_outputs`/ref_count/`succeeded`; см. §3.1. Запрет download/preview не заменяет проверки Worker.
- `job_inputs` создаются только Job Manager в одной транзакции с jobs после проверки gate; после создания неизменяемы. `job_inputs` — ссылки, не снимок состояния: Worker перечитывает актуальные `files`/`objects` под locks.


### 3.1. Допуск входов к обработке (processing gate; D-049-O3)

**Инвариант:** `processing_allowed = (file.status = 'ready' AND file.infected_at IS NULL AND file.scan_history_verified = true)`. Это тот же постоянный блок, что `release_allowed = (infected_at IS NULL AND scan_history_verified=true)`; `processing_allowed = (status='ready' AND release_allowed)`. Одного `status='ready'` недостаточно: legacy `ready` после миграции 0004/0005 имеет `scan_history_verified=false` и не допускается; clean rescan не сбрасывает `infected_at`/`scan_history_verified=false`; безопасный возврат доступа к legacy — только повторная загрузка как новый файл (D-049-O5 proposed/open; отдельный revalidation workflow требует ADR). Дополнительно проверяются: owner файла = owner задания (cross-owner запрещён по умолчанию), `object_id IS NOT NULL` и объект существует в `objects`/хранилище, SHA256/размер/формат соответствуют файлу и проходят admission/`resource_class`; `job_inputs` ссылается только на файлы owner. Любое нарушение — fail-closed, файл не читается и outputs не создаются.

**Текущая попытка и lease_token (Вариант A — token в `job_attempts`, без изменения схемы):** `jobs.attempts` — монотонный номер текущей попытки, увеличивается только при захвате нового lease под `J FOR UPDATE`; уникальность `(job_id, attempt_no)` в `job_attempts` гарантирует не более одной строки на номер. **Текущая попытка (SQL после `J FOR UPDATE`):** `SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a;` **Источник истины для `lease_token` — `job_attempts.lease_token` текущей попытки**; `jobs.lease_owner`/`jobs.lease_expires_at`/`jobs.heartbeat_at` хранят только текущие lease-метаданные. Колонки `jobs.lease_token` нет и не добавляется; отдельная миграция не нужна. Все проверки lease/попытки выполняются под `J(jobs FOR UPDATE)`, затем `A(job_attempts текущая строка FOR UPDATE)`; отсутствие/закрытие текущей попытки или несовпадение `attempt_no`/`lease_token`/`worker_id` — stale/anomaly → Case B/no-op (fail-closed), не открывать вход и не менять job/attempts. Закрытие A (ровно один раз под J→A): `finished_at=clock_timestamp()`, `status` = итог попытки (`failed`/`succeeded`/`cancelled`), `error` = error jsonb (worker_lost: `{"code":"worker_lost"}`).

**Пути и проверки:**
1. **Создание `POST /jobs`:** в одной tx под `F` xact advisory (owner, отсортированные owner_id) + `files FOR SHARE` (все входы, отсортированные `file_id`, dedupe) проверить каждый `input_file_ids`; только при успехе `INSERT jobs` + `INSERT job_inputs` + outbox `job.dispatch`. Любой blocked → **409 `release_blocked`** (`details`: `file_id`, `reason="ever_infected"|"legacy_unverified"`), rollback без job/`job_inputs`/outbox/idempotency-записи; внешний/неизвестный файл — 404 (IDOR до раскрытия gate).
2. **Создание `POST /batches`:** в одной tx проверить **каждый элемент** и **каждый** `input_file_ids` (включая дубли) до `INSERT`; blocked в любом месте или ошибка середины → **409 `release_blocked`** (`details.items[{index,file_id,reason}]`), полный rollback: нет parent, ни одного child, ни `job_inputs`, ни outbox; частично созданных заданий нет.
3. **Создание `job_inputs`:** только `Job Manager` внутри той же транзакции создания после gate; нет API/другого пути добавить/изменить `job_inputs` в обход gate; строки неизменяемы.
4. **Worker validation (Gate 1, `validating → processing`):** в одной tx `J FOR UPDATE` → `A FOR UPDATE` текущей попытки (SQL-выборка A из §3.1: `JOIN jobs j` + `FOR UPDATE OF a`) → проверить `status='validating'`, `a.lease_token=:token`, `a.worker_id=:worker_id`, `jobs.lease_owner`, `lease_expires_at > clock_timestamp()` (после получения lock) → `F` xact → `files FOR SHARE` ordered file_id → перечитать все входы/объекты и проверить `processing_allowed` + owner/object_id/object row/sha/размер/формат/admission. Valid lease+blocked → `validating → failed` (закрыть A: finished_at/status/error), `error.code="release_blocked"`, `retryable=false`, события/outbox в tx; stale/expired/status другой/нет открытой A → no-op без перехода/записей; объект не открывается, workdir без входа, outputs нет.
5. **Worker перед чтением (Gate 2):** непосредственно перед открытием/чтением/материализацией входа короткая tx: **`J FOR UPDATE` первым → `A FOR UPDATE` текущей попытки** → проверить `status='processing'`, `a.lease_token`, `a.worker_id`, `jobs.lease_owner`, `a.finished_at IS NULL`, `lease_expires_at > clock_timestamp()` (после получения J/A; повторно непосредственно перед open/hardlink) → `F` → `files FOR SHARE` ordered → `H` SHA sorted → `O` objects FOR SHARE ordered → проверить `processing_allowed`/object_id/sha, затем **только** `open(O_RDONLY)`/hardlink в собственный workdir под locks (без copy/read); после успешного open/hardlink commit/release J/A/F/X/H/O; Worker/плагин не открывают `objects/<sha>`/`quarantine` напрямую. **Stale/expired/lease сменён/attempt закрыт или сменился (Case B):** объект не открывается, jobs/attempts/events/outbox не меняются, rollback + только свой workdir; **действующий lease + blocked (Case A):** `processing → failed release_blocked` (`retryable=false`, события в tx, закрыть A), объект не открыт, outputs нет. Детали — §3.2, architecture §23.6, acceptance architecture §21.5.
6. **Worker promote (Gate 3):** в финальной tx `promote` до записи outputs/`files`/`job_outputs`/ref_count: `J FOR UPDATE` → `A FOR UPDATE` текущей попытки → проверить `status='processing'`, `a.lease_token=:token`, `a.worker_id=:worker_id`, `a.finished_at IS NULL`, `lease_expires_at > clock_timestamp()` → `F` → `X` inputs FOR SHARE → `H/O` outputs → `G`; все входы всё ещё `processing_allowed`, `object_id`/sha не изменились. **Stale (Case B):** rollback без outputs/events/изменений job/attempts, только свой workdir; новый Worker продолжает. **Valid lease + blocked (Case A):** публикация отменяется/rollback, outputs/files/`job_outputs`/ref_count не создаются, workdir очищается, задача → `failed release_blocked` (`retryable=false`) с событиями в tx, A закрывается. Успех: outputs+files+job_outputs+job succeeded+outbox+закрытие A (finished_at/status succeeded) в одной tx. Если Gate 3/promote прошёл, последующее изменение файла не ретроактивно.
7. **Ручной retry `POST /jobs/{id}/retry`:** в tx `failed/cancelled → queued`: `J FOR UPDATE` → `F` → `files FOR SHARE` перечитать все `job_inputs` и проверить `processing_allowed`; blocked → **409 `release_blocked`**, статус/attempts/outbox не меняются; blocked job нельзя оживить retry; незаблокированный retry снова проходит Gate 1/2/3. Token/attempt не меняются до следующего захвата; текущая попытка остаётся закрытой.
8. **Автоматический retry, recovery, повторная доставка Celery:** `retrying → queued`/dispatch не является допуском; каждый attempt проходит Gate 1/2/3. Lease recovery/`worker_lost`: recovery берёт `J FOR UPDATE`, затем `A FOR UPDATE` текущей попытки (`a.attempt_no = j.attempts`), перечитывает lease/token под lock, ждёт короткий J/A lock Gate 2/3; не меняет строку при актуальном lease; закрывает A (`finished_at=clock_timestamp(), status='failed', error={"code":"worker_lost"}`) при worker_lost; `retrying`/`failed` → следующий захват attempts+1/новая A; zombie/старый Worker со stale lease/старым attempt_no не может пройти Gate 2/3/promote и не меняет job/attempts/events; дубль сообщения Celery безопасен атомарным захватом `WHERE status='queued'`/no-op.
9. **Уже существующие задания на момент миграции:** после backfill 0004/0005 legacy `ready` становится `scan_history_verified=false` → `processing_allowed=false`; применяется только stop-the-world fence architecture §19.3/UPDATE_MANAGEMENT §4.1 (остановка всех старых API/tusd/hooks/workers/scanner/recovery/preview; принудительный DB ACL write fence — REVOKE INSERT/UPDATE/DELETE/TRUNCATE и column-level DML/sequence write у `app_rw`, проверка ownership/членства/`has_*`=false; `default_transaction_read_only` только предохранитель; повторный ACL-revoke после DDL/грантов включая `trash_batches`; migration под `LOCK TABLE files, folders IN ACCESS EXCLUSIVE`, rollout новой версии с `app_rw` SELECT-only, readiness, точное восстановление ACL, только затем resume; старая версия с write не запускается, rollback — UPDATE_MANAGEMENT §6.1); `queued`/`validating`/`retrying`/`processing` при следующем Gate/attempt → `failed` `release_blocked` (`retryable=false`) без чтения/публикации; zombie не promote. Уже опубликованные до миграции outputs не пересчитываются/не удаляются.
10. **Конкурентность:** все пути (создание, batch, retry, Worker Gate 1/2/3, trash/restore/rescan/purge/upload-finish) сериализуются в порядке `J(jobs FOR UPDATE, ordered job_id) → A(job_attempts текущая попытка FOR UPDATE, ordered job_id/attempt_no) → F → S → R → X → Q → H → O → G`; job-scoped tx берут J первым, A после J и до F, F до чтения folders/files; перечитывание актуальных признаков под locks, не кэш/`job_inputs` snapshot. Если блокировка закоммичена раньше — gate отказывает до чтения; если gate раньше — Gate 3 не публикует результат после последующей блокировки; ни одно расписание не позволяет Worker начать обработку blocked-файла; stale Worker не открывает вход и не меняет job.
11. **Ошибки/статусы:** новых статусов нет. API: 409 `release_blocked` при creation/retry. **Case A (действующий lease + blocked):** `validating→failed` (Gate 1) или `processing→failed` (Gate 2/3), закрытие текущей A (`finished_at/status/error`); `jobs.error={"code":"release_blocked","message":"input is release-blocked","details":{"file_id":...,"reason":"ever_infected|legacy_unverified"},"retryable":false}`; `job.status_changed`/`job.failed`/outbox/audit в tx; `job.succeeded`, outputs, `job_outputs`, ref_count не создаются. **Case B (lease stale/expired/сменён/status другой/attempt закрыт или другой attempt_no):** Worker не меняет `jobs.status/error/attempts/finished_at`, не пишет `job.failed`/события/outbox/audit, не трогает `job_attempts` (ни новую, ни старую попытку), не перезаписывает результат; rollback/no-op, закрывает только свои fd/hardlink и удаляет свой workdir. Действующий lease + object missing/sha/format/admission (не блок-политика) → failed `validation`/`unsupported` (retryable=false) в tx, закрыть A, без outputs, не `release_blocked`. `release_blocked` не маскируется под 403 `scan_blocked` для ready legacy.
12. **Heartbeat/lease expiry:** heartbeat в tx берёт `J FOR UPDATE`, затем `A FOR UPDATE` текущей попытки (`a.attempt_no = j.attempts AND finished_at IS NULL`), проверяет `a.lease_token=:token`, `a.worker_id=:worker_id`, `jobs.status IN ('validating','processing')`, `jobs.lease_owner=:worker_id`, `jobs.lease_expires_at > clock_timestamp()`; затем обновляет только `jobs.lease_expires_at=clock_timestamp()+interval '60 seconds'`, `heartbeat_at=clock_timestamp()`, `updated_at=clock_timestamp()` условным UPDATE с EXISTS на текущую A/токен (SQL — §4). Истёкший lease не продлевается/не оживляется. Если heartbeat не продлил (0 строк/нет A/несовпадение token/истёк) — Worker прекращает новые шаги, очищает workdir; Gate 2 с истёкшим lease/старым attempt → Case B без open; старый Worker после смены attempt/lease не может перевести job в failed или изменить A.


### 3.2. Gate 2: lease/job lock protocol (Stage 6+)

- **Lock order:** `J (jobs FOR UPDATE, первый lock) → A (job_attempts текущая попытка FOR UPDATE, ordered job_id/attempt_no) → F (folder-tree xact advisory) → X (files FOR SHARE, ordered file_id) → H (SHA xact advisory, sorted) → O (objects FOR SHARE, ordered object_id) → G (ObjectStore flock при open, если используется)`. Все `jobs` в многозадачной tx — ordered `job_id`, затем все текущие `job_attempts` ordered `job_id/attempt_no`; никто не держит F/X/A при ожидании J; deadlock-free (`J→A→F→S→R→X→Q→H→O→G`, architecture §17.2).
- **Проверка после получения J (не до):** `J FOR UPDATE` → `A FOR UPDATE` текущей попытки (SQL-выборка A из §3.1: `SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a`); проверить `status='processing'`, `a.lease_token=:token`, `a.worker_id=:worker_id`, `jobs.lease_owner=:worker_id`, `cancel_requested_at IS NULL`, `lease_expires_at > clock_timestamp()` (DB clock после ожидания lock); **повторно проверить `lease_expires_at > clock_timestamp()` и неизменность A/token непосредственно перед open/hardlink под теми же J/A** (время могло пройти при проверке H/O). Истёкший lease/нет A/чужой attempt → Case B/rollback без open даже если recovery ещё не обновил строку.
- **Locks держатся:** J/A/F/X/H/O/G — от проверки до фактического `open(O_RDONLY|O_NOFOLLOW)` или `link()`/hardlink в собственный workdir (без копирования/чтения/хеширования); после успешного open/hardlink — commit/release; Worker/плагин читает только открытый fd/immutable workdir. Большой файл не копируется под locks.
- **Освобождение:** commit/rollback сразу после open/hardlink; при ошибке/rollback PostgreSQL снимает locks, Worker закрывает fd/удаляет частичные hardlink/workdir; затем copy/read без DB locks/tx.
- **Зачем безопасно после release:** объект content-addressed и immutable (sealed); открытый fd удерживает inode, hardlink в workdir — ссылку на inode; даже если purge/GC удалит `objects/<path>`/object row, ядро не освободит данные, пока fd/ссылка живы; in-place модификации объекта нет; Gate 3 перед публикацией заново проверит `processing_allowed`/lease и отменит outputs при блокировке.
- **Recovery ждёт J/A:** recovery/lease sweep берёт `J FOR UPDATE`, затем `A FOR UPDATE` текущей попытки и перечитывает `jobs.status`/`lease_expires_at`/`a.lease_token` под lock; он ждёт только короткую tx Gate 2 (open/hardlink), не копирование; после commit при истёкшем lease закрывает A и переводит `worker_lost→retrying/failed` (очищает lease-поля jobs). Gate 2/3, ждущий recovery, после commit читает новую A/`attempt_no`/token/status/lease; несовпадение → Case B без open/записи. Пример: Recovery первым взял J/A и обновил lease/attempts → старый Worker не открывает; Gate 2 первым взял J/A → Recovery ждёт, Worker открывает только при ещё действующем lease.
- **Два Worker с разными lease_token (разные attempt_no/token в job_attempts):** оба начинают с `J FOR UPDATE` → `A FOR UPDATE`; одновременно Gate 2 пройти не могут — второй видит несовпадение attempt_no/token/status или закрытую A → Case B; открывает только владелец актуальной строки A. Старый Worker не может обновить A нового attempt: все UPDATE `job_attempts` адресуются только к locked current row (`id/attempt_no/lease_token`), и только после успешной проверки под J/A; Case B не делает записей в job_attempts вообще.
- **Cancel/retry/recovery/heartbeat/Gate 1/Gate 3:** все берут `J` первым; операции, читающие/меняющие текущую попытку (Gate 1/2/3, heartbeat, recovery, закрытие attempt при Cancel), берут `A` после J; F/X только после J/A. Поэтому они не могут изменить lease/status/attempt между проверкой Gate 2 и open; heartbeat не продлевает истёкший lease; stale Worker не меняет jobs/attempts/events/outbox и не перезаписывает результат нового Worker.
- **Case A vs Case B:** Case A (действующий lease + `processing_allowed=false`/blocked) → атомарный `failed release_blocked`, `retryable=false`, события/outbox в tx, объект не открыт/outputs нет. Case B (lease истёк/сменён/status другой) → rollback/no-op, никаких изменений задания/attempts/событий; только свой workdir/fd cleanup. Полные acceptance — architecture §21.5.

## 4. Идемпотентность и leases

- **Создание**: `Idempotency-Key` (unique per owner) защищает от дублей при ретраях клиента.
- **Доставка**: Celery at-least-once (acks_late + visibility_timeout). Повторное сообщение для той же задачи безопасно: Worker делает атомарный захват `WHERE status='queued'`; если статус уже processing/validating/retrying/succeeded/failed — no-op (ack) или конфликт по статусу; захват не является допуском к чтению — обязательны Gate 1/2/3 §3.1. Дубль никогда не обходит processing gate и не создаёт outputs для blocked-входа.
- **Lease (Вариант A — token в `job_attempts`, без `jobs.lease_token`):** при захвате Worker в одной tx выполняет атомарный захват `WHERE status='queued'` (SQL в таблице переходов §3), увеличивает `attempts` на 1 (`attempt_no`), пишет в `jobs` `lease_owner`, `lease_expires_at=clock_timestamp()+interval '60 seconds'`, `heartbeat_at`, `started_at` и вставляет `INSERT INTO job_attempts(job_id, attempt_no, worker_id, lease_token, started_at, status) VALUES (:job_id, :returned_attempts, :worker_id, gen_random_uuid(), clock_timestamp(), 'validating') RETURNING id, lease_token;`. Текущая попытка = `SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a`; уникальность `(job_id, attempt_no)` гарантирует единственность; источник истины токена — `job_attempts.lease_token`, а `jobs.lease_owner/lease_expires_at` — текущие lease-метаданные. Токен и попытка не меняются при retry/backoff; меняются только при новом захвате (attempts+1, новая A).
- **Heartbeat (каждые 15 с, отдельный поток; SQL без `jobs.lease_token`):**
```sql
-- в одной короткой tx:
-- J: SELECT j.* FROM jobs j WHERE j.id = :job_id FOR UPDATE;
-- A: SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id
--      WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a;
-- проверить a.lease_token=:token, a.worker_id=:worker_id, j.status, j.lease_owner, j.lease_expires_at > clock_timestamp();
UPDATE jobs j
SET lease_expires_at = clock_timestamp() + interval '60 seconds',
    heartbeat_at = clock_timestamp(),
    updated_at = clock_timestamp()
WHERE j.id = :job_id
  AND j.status IN ('validating','processing')
  AND j.lease_owner = :worker_id
  AND j.lease_expires_at > clock_timestamp()
  AND EXISTS (
      SELECT 1 FROM job_attempts a
      WHERE a.job_id = j.id
        AND a.attempt_no = j.attempts
        AND a.lease_token = :token
        AND a.worker_id = :worker_id
        AND a.finished_at IS NULL
  );
```
  0 строк/нет A/несовпадение token/истёк → Worker считает lease потерянным; **истёкший lease не продлевается/не оживляется**. Запись результата/статуса, Gate 1/2/3, закрытие attempt и Recovery берут `J FOR UPDATE`, затем `A FOR UPDATE` текущей попытки и проверяют `a.lease_token`/`a.worker_id`/`jobs.lease_expires_at > clock_timestamp()` под lock; stale/expired Worker не меняет `jobs.status/error/attempts`, `job_attempts`, events/outbox, не проходит Gate 2 (объект не открывается) и не публикует outputs. Recovery/lease sweep ждёт короткий J/A lock Gate 2/3 и перечитывает lease/attempt под lock. `jobs.lease_token` не существует и нигде не используется.
- **Результаты**: promote outputs идемпотентен по SHA256 (объект уже есть → ref_count++ только если ссылка новая); `job_outputs` unique (job_id, file_id).

## 5. Приоритеты и справедливость

- `jobs.priority` 0–9 (9 высший; default 5). Диспетчеризация: `ORDER BY priority DESC, created_at` внутри семейства.
- Celery+Redis priority: `task_queue_max_priority=10`, `priority_steps` — поддерживается, но семантика Redis-приоритетов ограниченна; **истинный порядок обеспечивает Scheduler на стороне БД** (он выбирает, какие queued-задачи диспетчеризовать), брокерные приоритеты — вторичны (D-028).
- Справедливость: round-robin между пользователями при равных приоритетах (Personal Server — фактически один пользователь, механизм заложен).
- Maintenance-задачи не должны голодать: отдельная очередь/контейнер, минимальная concurrency 1.

## 6. Повторы и классификация ошибок

Классы ошибок (`jobs.error.code`):

| Класс | Примеры | Повтор |
|-------|---------|--------|
| `validation` | битый вход, неверный формат, размер > cap | нет |
| `release_blocked` | вход `processing_allowed=false` (infected/legacy `scan_history_verified=false`) на creation/retry/Worker Gate 1/2/3 **при действующем lease (Case A)**; error.code=`release_blocked`, retryable=false | нет |
| (stale/expired Case B) | не ошибка задания: Worker не владеет lease/status изменился; **никаких статусов/error/attempts/events/outbox**; локальный cleanup/no-op | — |
| `unsupported` | нет маршрута конвертации | нет |
| `transient` | таймаут subprocess, временный сбой инструмента, OOM-kill дочернего процесса | да |
| `resource` | admission re-check fail, диск/память | да, с увеличенным backoff |
| `permanent` | внутренняя ошибка плагина, несовместимость | нет |
| `quality_failed` | QA verdict=fail | нет (детерминированный результат) |
| `worker_lost` | lease истёк, Worker убит | да, если attempts<max |
| `cancelled` | отмена | нет |

Политика: `max_attempts=3` (OCR: 2 — дорогие задачи), backoff `30с × 2^(attempt-1) + jitter(0..10с)`, cap 15 мин. `retrying` → Scheduler переводит в queued по `next_retry_at` (не допуск: Worker заново проходит Gate 1/2/3); если вход стал blocked при действующем lease — `failed` `release_blocked`, без дальнейших повторов/выходов; stale Worker (Case B) не меняет задание/attempts/events. Ручной retry доступен для failed/cancelled только если все входы `processing_allowed` под locks (J→F→X); blocked → 409 `release_blocked` без перехода/outbox (аудит по существующим правилам). `release_blocked` не повторяется автоматически. Повторы transient не должны повторять немодифицируемые операции вслепую: каждый attempt начинает с чистого workdir и заново проходит Gate 2/3 под J→A/lease.

## 7. Отмена

1. API `POST /jobs/{id}/cancel`: транзакция статус → `cancel_requested` + outbox; для queued/retrying — Sweep немедленно переводит в `cancelled` (задача ещё не исполняется; диспетчеризованное сообщение будет no-op).
2. Для processing: Worker проверяет флаг между шагами конвейера и в heartbeat-цикле; cooperatively останавливает subprocess (SIGTERM процесс-группе → 5 с → SIGKILL), очищает workdir, переход `cancelled`.
3. Если Worker мёртв: lease sweep переводит `cancel_requested` → `cancelled` после истечения lease.
4. Частичные результаты отменённой задачи не публикуются (workdir удаляется); уже promote-нутые объекты (редкий случай многошагового конвейера) помечаются и убираются GC.
5. Batch cancel: отменяются все незавершённые дети; parent → cancelled когда все дети терминальны.

## 8. Batch processing (parent/child)

- `POST /batches`: parent `type=batch, family=maintenance` (агрегация), дети `type=convert` с `parent_id`, каждый со своим Idempotency-Key = `batch_id:item_index`. В одной транзакции проверяются `processing_allowed` **каждого элемента/каждого `input_file_ids`** под locks; любой blocked → 409 `release_blocked` с полным rollback (нет parent/детей/`job_inputs`/outbox). Runtime: каждый ребёнок проходит Gate 1/2/3; blocked-ребёнок → `failed release_blocked` без outputs, остальные по `on_error`; blocked-элемент никогда не даёт результата.
- Политика `on_error`: `continue` (default) — остальные дети продолжают; `fail_fast` — при первом failed остальные queued-дети отменяются.
- Статус parent вычисляется транзакционно при терминализации каждого ребёнка: все succeeded → succeeded; есть failed и политика continue → succeeded с `quality_verdict=warn` и сводкой (частичный успех отражается в payload, не новым статусом — статусы фиксированы); все cancelled → cancelled; fail_fast с failed → failed.
- События: `batch.progress` (done/total, троттлинг), `batch.completed` (сводка). Прогресс parent = среднее прогресса детей. `job.failed` blocked-ребёнка отражается в сводке; `job.succeeded` для blocked-ребёнка не эмитится.
- Лимиты: максимальный размер batch (settings, default 100 items); дети диспетчеризуются с учётом concurrency семейства (пакет не должен монополизировать очередь — Scheduler чередует с одиночными задачами).

## 9. Outbox и Event System

- Таблица `events` = Outbox (`published_at IS NULL`) + долговременная история (DATABASE.md §3.11). Конверт и таксономия — API_SPECIFICATION.md §8.
- **Relay**: цикл 250 мс, батч 100, `FOR UPDATE SKIP LOCKED`; публикация в Redis `events:user:{id}` / `events:admin`; затем `published_at=now()`. Порядок per-aggregate сохраняется (seq). Публикация до отметки ⇒ at-least-once (возможен дубль — потребители идемпотентны).
- **WS/SSE Gateway** (в `api`): подписка на Redis-каналы, фильтрация по правам, fanout подключённым клиентам. Потеря клиента не влияет на БД.
- **Догоняние**: клиент хранит `last_seq`; при reconnect — REST `/events?after_seq=` или WS `catch_up`. Разрыв seq ⇒ catch-up. REST — источник актуального состояния сущностей.
- **Троттлинг**: `job.progress` coalescing ≤1/с на задачу; resource samples в WS ≤1/2с.
- **Retention**: events 365 дней → архивация в бэкап + удаление (долговременная история сохраняется в архивах).
- **Потеря Redis**: pub/sub-сообщения теряются, но события остаются в PG; Recovery переподписывает gateway и при необходимости повторно публикует unpublished; клиенты догоняют через REST. Критическое состояние не теряется (инвариант).

## 10. Recovery (сводка; детали RECOVERY.md)

- **Lease sweep** (30 с): `SELECT j.* FROM jobs j WHERE j.status IN ('processing','validating') AND j.lease_expires_at < clock_timestamp() FOR UPDATE;` (J, ordered job_id); затем `A FOR UPDATE` текущей попытки (`a.attempt_no = j.attempts`, `finished_at IS NULL`); под lock перечитать `lease_expires_at`/status/token; если всё ещё истёк → закрыть A (finished_at/status/error worker_lost), jobs → retrying/failed, очистить lease-поля jobs; cancel_requested с истёкшим lease → cancelled и закрыть A. Sweep ждёт короткий J/A lock Gate 2/3 и не меняет строку при актуальном lease/новом attempt; истёкший lease не продлевается heartbeat; при отсутствии/несовпадении A — anomaly fail-closed/alert, не трогать новую попытку.
- **Dispatch sweep**: queued без dispatched-прогресса > 5 мин → повторная диспетчеризация (идемпотентно).
- **Retry sweep**: retrying с `next_retry_at ≤ now()` → queued + dispatch; это не допуск — Worker проходит Gate 1/2/3, blocked вход → `failed release_blocked` без чтения/outputs.
- **Startup reconciliation** (api/worker при старте): сверка своих in-flight задач, переподписка Redis, повторный dispatch потерянного; осиротевшие workdir — очистка. Ни startup reconciliation, ни повторный dispatch не обходят processing gate/lease_token.
- **Redis rebuild**: при недоступности Redis API переходит в degraded (чтение из PG работает, запись задач — 503 если broker необходим для dispatch; события копятся в outbox и будут доставлены после восстановления).

## 11. Наблюдаемость очередей

- Метрики: queue depth (PG `jobs` по статусам — истина; Celery inspect — дополнение), running per family, dispatch latency (created→started), execution duration, retry rate, failure rate by error class, lease expirations.
- Глубины очередей, effective concurrency, динамический бюджет и причина ограничения запуска — на странице System Resources; alert при depth > порога и росте latency (RESOURCE_MANAGEMENT.md §12).
- Логи Worker: job_id, attempt, lease_token, stage, durations; OTel span `job.execute` с дочерними `plugin.convert`, `qa.verify`.

## 12. Запреты (чеклист)

1. Конвертация в HTTP-запросе — запрещена.
2. `send_task` до коммита транзакции — запрещён.
3. Redis как единственный источник состояния задачи — запрещён.
4. Celery result backend как источник истины — запрещён.
5. Слепой UPDATE статуса без проверки ожидаемого статуса/lease — запрещён.
6. Длинные транзакции на время конвертации — запрещены.
7. Повторная доставка не должна приводить к дублю результатов — обеспечивать идемпотентностью.
8. Чтение Worker'ом объекта входа в обход `processing_allowed`/Gate 1/2/3 или напрямую из `objects`/`quarantine` — запрещено; `status='ready'` без `infected_at IS NULL AND scan_history_verified=true` не является допуском (D-049-O3).
9. Gate 2 без `J(jobs FOR UPDATE)` → `A(job_attempts текущая попытка FOR UPDATE)` → проверки `a.lease_token`/`a.worker_id`/`jobs.lease_expires_at > clock_timestamp()` под lock или удержание копирования/чтения большого файла под locks — запрещены; stale/expired Worker не открывает объект и не меняет job/attempts/events; SQL с несуществующим `jobs.lease_token` запрещён.
10. Возобновление записи/upload/dispatch/processing при незавершённом rollout или старом writer после backfill 0004/0005 — запрещено (stop-the-world §14 / architecture §19.3).


## 13. Обязательные тесты processing gate (D-049-O3)

Минимальный набор (детальные сценарии и ожидаемые статусы — `docs/architecture/STAGE_5_4_FILE_MANAGER_ARCHITECTURE.md` §21.3):
1. legacy `ready` (`scan_history_verified=false`) в `POST /jobs` → 409 `release_blocked`, нет job/`job_inputs`/outbox.
2. `POST /batches`: blocked в любом элементе/файле → 409 и полный rollback (включая ошибку середины batch).
3. Существующий `queued` job после миграции → Worker `failed release_blocked` без чтения/выходов.
4. Worker Gate 2 непосредственно перед чтением: файл изменён после создания/validation → отказ без открытия объекта/чтения.
5. Ручной retry blocked job → 409 без изменения статуса; retry незаблокированного job снова проходит Gate.
6. Recovery/lease sweep/дубль Celery/zombie lease не обходят Gate и не публикуют outputs.
7. Изменение файла между Gate 2 и promote → Gate 3 отменяет публикацию (нет outputs/`job_outputs`/ref_count).
8. Гонки job creation/batch vs trash/restore/rescan/purge/upload-finish детерминированы locks; blocked-файл никогда не читается.
9. `job_inputs` нельзя создать/изменить в обход Job Manager; атомарность jobs+job_inputs+outbox.
10. `infected_at`/`scan_history_verified=false` не сбрасываются ни одним путём; clean rescan не разрешает; новый файл после повторной загрузки (`true`, `infected_at=NULL`) допускается.
11. **Gate 2 lease/lock (детально architecture §21.5):** lease истёк до Gate 2 (recovery ещё не обновил) → объект не открыт; проверка текущей A/`a.attempt_no = j.attempts`/`lease_token` в `job_attempts` (без `jobs.lease_token`); recovery первым взял J → старый Worker не открыт/не изменил job; Gate 2 первым взял J → recovery ждёт, open только при действующем lease; после смены lease старый Worker не может failed/attempts/events; новый Worker продолжает; два Worker с разными token не проходят одновременно; stale Worker не создаёт outputs/outbox/attempts; valid lease+blocked → failed release_blocked; rollback/open error освобождает J/A/F/X/H/O locks/fd/hardlink; большой файл не держит DB locks на copy; heartbeat не оживляет истёкший lease; deadlock-free с cancel/retry/recovery/heartbeat.
12. **Stop-the-world migration 0004/0005 (architecture §21.6/§19.3 / UPDATE_MANAGEMENT §4.1):** старый API/tusd hooks/scanner/worker не пишут после принудительного ACL fence (DML/column/sequence у `app_rw` отозваны; `SET default_transaction_read_only=off` не помогает; ownership/членство/runtime `app_migrator` проверены); конкурентный INSERT блокируется table lock и не проскакивает backfill; повторный ACL-revoke после DDL/грантов включая `trash_batches`; invariant/count failure→rollback; partial rollout/readiness failure не снимает maintenance/ACL; readiness под SELECT-only без DML; точное восстановление ACL только после полного rollout; rollback не выставляет legacy true и не запускает старую версию с write; Worker paused/readiness-only до resume.


## 14. Остановка на время migration 0004/0005 (maintenance/readiness-only)

Для stop-the-world миграции File Manager (architecture §19.3, UPDATE_MANAGEMENT §4.1) новая версия Worker обязана поддерживать запуск в maintenance/readiness-only: Worker отвечает на readiness/ping, проверяет окружение/БД/sandbox под `app_rw` с SELECT-only (DML-гранты отозваны), но **не захватывает lease, не consume broker-сообщения, не читает/не пишет файлы/не вызывает conversion/preview/cleanup**; `jobs.lease_token` не существует, heartbeat/recovery/Gate работают через J→A (`job_attempts` текущая попытка). Scheduler/Beat dispatch paused; Event Relay/upload hooks/API write-пути заблокированы maintenance/ingress + принудительным DB ACL fence (REVOKE DML/column/sequence у `app_rw`; `default_transaction_read_only` только предохранитель). Только после полного rollout, readiness всех API/Worker/hook/scanner, проверки `scan_history_verified=true=0`/count/ACL=false и точного восстановления ACL из снапшота fence снимается, после чего Worker переводится в consume, dispatch возобновляется; существующие legacy queued/processing задания завершаются по Gate 1/2/3 `failed release_blocked` без чтения/outputs. При ошибке/partial rollout Worker остаётся paused, fence/ACL не снимается; старая версия с write не запускается.
