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
| queued | validating | Worker | `UPDATE ... WHERE status='queued'` (атомарный захват), lease, attempt++ |
| validating | processing | Worker | Gate 1 под `F` xact + `File FOR SHARE` (ordered): **все** `job_inputs` удовлетворяют `processing_allowed = (status='ready' AND infected_at IS NULL AND scan_history_verified=true)` (§3.1), owner/object_id/object row/sha/размер/формат/admission re-check; иначе `validating → failed` с `error.code='release_blocked'`, `retryable=false` |
| validating | failed | Worker | ошибка валидации/unsupported/`release_blocked` (Gate 1: blocked/legacy/object/owner/format/admission); retryable=false; вход не читается, outputs нет |
| processing | succeeded | Worker | outputs promote + QA verdict pass/warn; finished_at |
| processing | failed | Worker | permanent/quality_failed/`release_blocked` (Gate 2/3: вход стал non-processing_allowed/object missing/lease/ошибка); error jsonb; при release_blocked retryable=false, outputs не публикуются |
| processing | retrying | Worker | transient/resource; next_retry_at = now + backoff |
| retrying | queued | Scheduler | next_retry_at ≤ now; повторный dispatch |
| queued/validating/processing/retrying | cancel_requested | API | cancel_requested_at; для processing — сигнал Worker |
| cancel_requested | cancelled | Worker/Sweep | subprocess остановлен, workdir очищен; для queued — немедленно sweep-ом |
| failed/cancelled | queued | API (retry) | явная команда пользователя; `POST /jobs/{id}/retry` под locks проверяет `processing_allowed` всех `job_inputs`; blocked → **409 `release_blocked`** без перехода/outbox; иначе queued, attempts не сбрасывается, новая попытка (снова проходит Gate 1/2/3) |
| processing/validating | retrying/failed | Recovery sweep | lease истёк (worker_lost): attempts<max → retrying, иначе failed; следующий attempt всегда проходит Gate 1/2/3, blocked → failed `release_blocked` (retryable=false); zombie с истёкшим lease не публикует outputs |

Инварианты:

- Переходы выполняет **только Job Manager** (сервисный слой), атомарным `UPDATE ... WHERE status=<ожидаемый> RETURNING`; 0 строк ⇒ конфликт, повторное чтение.
- Терминальные статусы неизменяемы, кроме явного ручного retry (failed/cancelled → queued).
- Каждый переход пишет `events(job.status_changed)` в той же транзакции; `job.progress` — отдельное событие с троттлингом ≤1/с.
- `succeeded` возможен только с записанными outputs и Quality Report (verdict pass или warn; fail ⇒ failed).
- **Заблокированный вход:** `processing_allowed=false` (включая legacy `ready` с `scan_history_verified=false` после 0004 и любой `infected_at IS NOT NULL`) никогда не читается Worker'ом и не приводит к outputs/files/`job_outputs`/ref_count/`succeeded`; см. §3.1. Запрет download/preview не заменяет проверки Worker.
- `job_inputs` создаются только Job Manager в одной транзакции с jobs после проверки gate; после создания неизменяемы. `job_inputs` — ссылки, не снимок состояния: Worker перечитывает актуальные `files`/`objects` под locks.


### 3.1. Допуск входов к обработке (processing gate; D-049-O3)

**Инвариант:** `processing_allowed = (file.status = 'ready' AND file.infected_at IS NULL AND file.scan_history_verified = true)`. Это тот же постоянный блок, что `release_allowed = (infected_at IS NULL AND scan_history_verified=true)`; `processing_allowed = (status='ready' AND release_allowed)`. Одного `status='ready'` недостаточно: legacy `ready` после миграции 0004/0005 имеет `scan_history_verified=false` и не допускается; clean rescan не сбрасывает `infected_at`/`scan_history_verified=false`; безопасный возврат доступа к legacy — только повторная загрузка как новый файл (D-049-O5 proposed/open; отдельный revalidation workflow требует ADR). Дополнительно проверяются: owner файла = owner задания (cross-owner запрещён по умолчанию), `object_id IS NOT NULL` и объект существует в `objects`/хранилище, SHA256/размер/формат соответствуют файлу и проходят admission/`resource_class`; `job_inputs` ссылается только на файлы owner. Любое нарушение — fail-closed, файл не читается и outputs не создаются.

**Пути и проверки:**
1. **Создание `POST /jobs`:** в одной tx под `F` xact advisory (owner, отсортированные owner_id) + `files FOR SHARE` (все входы, отсортированные `file_id`, dedupe) проверить каждый `input_file_ids`; только при успехе `INSERT jobs` + `INSERT job_inputs` + outbox `job.dispatch`. Любой blocked → **409 `release_blocked`** (`details`: `file_id`, `reason="ever_infected"|"legacy_unverified"`), rollback без job/`job_inputs`/outbox/idempotency-записи; внешний/неизвестный файл — 404 (IDOR до раскрытия gate).
2. **Создание `POST /batches`:** в одной tx проверить **каждый элемент** и **каждый** `input_file_ids` (включая дубли) до `INSERT`; blocked в любом месте или ошибка середины → **409 `release_blocked`** (`details.items[{index,file_id,reason}]`), полный rollback: нет parent, ни одного child, ни `job_inputs`, ни outbox; частично созданных заданий нет.
3. **Создание `job_inputs`:** только `Job Manager` внутри той же транзакции создания после gate; нет API/другого пути добавить/изменить `job_inputs` в обход gate; строки неизменяемы.
4. **Worker validation (Gate 1, `validating → processing`):** в tx перехода под `F` xact + `File FOR SHARE` (ordered) перечитать все входы/объекты и проверить `processing_allowed` + owner/object_id/object row/sha/размер/формат/admission; иначе `validating → failed`, `error.code="release_blocked"`, `retryable=false`, объект не открывается, workdir без входа, outputs нет.
5. **Worker перед чтением (Gate 2):** непосредственно перед открытием/чтением/материализацией входа (fd/hardlink/copy в workdir) отдельная короткая tx под теми же locks перечитывает `files`/`objects` и проверяет `job.status`/`lease_token`/`processing_allowed`/object_id/sha; только после успеха guarded API Storage Manager (`open_job_input` или эквивалент) открывает объект и удерживает locks до создания fd/hardlink/copy. Worker/плагин **не открывает** `objects/<sha>`/`quarantine` напрямую по `job_inputs`/sha и читает только immutable workdir/fd. При отказе — workdir очищается, `processing → failed` `release_blocked` (или `validating → failed`, если Gate 1), содержимое не читается.
6. **Worker promote (Gate 3):** в финальной tx `promote` до записи outputs/`files`/`job_outputs`/ref_count под locks снова проверить `job.status='processing'`/lease_token и все входы: всё ещё `processing_allowed`, `object_id`/sha не изменились. Если вход стал non-processing_allowed во время обработки — публикация отменяется/rollback, outputs/files/`job_outputs`/ref_count не создаются, workdir очищается, задача → `failed` `release_blocked` (`retryable=false`). Если успел пройти Gate 3/promote, последующее изменение файла не ретроактивно.
7. **Ручной retry `POST /jobs/{id}/retry`:** в tx `failed/cancelled → queued` под locks перечитать все `job_inputs` и проверить `processing_allowed`; blocked → **409 `release_blocked`**, статус/attempts/outbox не меняются; blocked job нельзя оживить retry; незаблокированный retry снова проходит Gate 1/2/3.
8. **Автоматический retry, recovery, повторная доставка Celery:** `retrying → queued`/dispatch не является допуском; каждый attempt проходит Gate 1/2/3. Lease recovery/`worker_lost` → `retrying`/`failed`, следующий attempt снова проверяет; zombie с истёкшим `lease_token` не может пройти Gate 2/3/promote; дубль сообщения Celery безопасен атомарным захватом `WHERE status='queued'`/no-op для processing/succeeded/failed. Blocked-вход не читается и не даёт outputs ни в одном из этих путей.
9. **Уже существующие задания на момент миграции:** после backfill 0004/0005 legacy `ready` становится `scan_history_verified=false` → `processing_allowed=false`; `queued`/`validating`/`retrying`/`processing` при следующем Gate/attempt → `failed` `release_blocked` (`retryable=false`) без чтения/публикации; миграционная процедура — пауза dispatch/остановка/выдерживание Worker'ов (§19 architecture); zombie не promote. Уже опубликованные до миграции outputs не пересчитываются/не удаляются.
10. **Конкурентность:** все пути (создание, batch, retry, Worker Gate 1/2/3, trash/restore/rescan/purge/upload-finish) сериализуются `F` xact + `files` row locks в порядке §3/архитектуры; перечитывание актуальных признаков под locks, не кэш/`job_inputs` snapshot. Если блокировка закоммичена раньше — gate отказывает до чтения; если gate раньше — Gate 3 не публикует результат после последующей блокировки; ни одно расписание не позволяет Worker начать обработку blocked-файла.
11. **Ошибки/статусы:** новых статусов нет. API: 409 `release_blocked` при creation/retry; Worker: `validating→failed` (Gate 1) или `processing→failed` (Gate 2/3), `jobs.error={"code":"release_blocked","message":"input is release-blocked","details":{"file_id":...,"reason":"ever_infected|legacy_unverified"},"retryable":false}`; `job.status_changed`/`job.failed` в tx перехода; `job.succeeded`, outputs, `job_outputs`, ref_count не создаются. События/схема не меняются; `release_blocked` не маскируется под 403 `scan_blocked` для ready legacy.
12. **Batch runtime:** если файл стал blocked после создания batch, affected child проходит свои Gate и → `failed release_blocked` без outputs; остальные дети по `on_error` (`continue`/`fail_fast`), parent summary отражает failed; blocked-элемент никогда не даёт результата.

## 4. Идемпотентность и leases

- **Создание**: `Idempotency-Key` (unique per owner) защищает от дублей при ретраях клиента.
- **Доставка**: Celery at-least-once (acks_late + visibility_timeout). Повторное сообщение для той же задачи безопасно: Worker делает атомарный захват `WHERE status='queued'`; если статус уже processing/validating/retrying/succeeded/failed — no-op (ack) или конфликт по статусу; захват не является допуском к чтению — обязательны Gate 1/2/3 §3.1. Дубль никогда не обходит processing gate и не создаёт outputs для blocked-входа.
- **Lease**: при захвате Worker пишет `lease_owner`, `lease_expires_at = now()+60s`, создаёт `job_attempts` с `lease_token`. Heartbeat каждые 15 с продлевает lease (отдельный поток/гринлет, не блокируется конвертацией). Запись результата/статуса и Gate 2/3 проверяют `lease_token` — «зомби»-Worker с истёкшим lease не может перезаписать состояние/пройти processing gate/опубликовать outputs.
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
| `release_blocked` | вход `processing_allowed=false` (infected/legacy `scan_history_verified=false`) на creation/retry/Worker Gate 1/2/3; error.code=`release_blocked`, retryable=false | нет |
| `unsupported` | нет маршрута конвертации | нет |
| `transient` | таймаут subprocess, временный сбой инструмента, OOM-kill дочернего процесса | да |
| `resource` | admission re-check fail, диск/память | да, с увеличенным backoff |
| `permanent` | внутренняя ошибка плагина, несовместимость | нет |
| `quality_failed` | QA verdict=fail | нет (детерминированный результат) |
| `worker_lost` | lease истёк, Worker убит | да, если attempts<max |
| `cancelled` | отмена | нет |

Политика: `max_attempts=3` (OCR: 2 — дорогие задачи), backoff `30с × 2^(attempt-1) + jitter(0..10с)`, cap 15 мин. `retrying` → Scheduler переводит в queued по `next_retry_at` (не допуск: Worker заново проходит Gate 1/2/3); если вход стал blocked — `failed` `release_blocked`, без дальнейших повторов/выходов. Ручной retry доступен для failed/cancelled только если все входы `processing_allowed` под locks; blocked → 409 `release_blocked` без перехода/outbox (аудит по существующим правилам). `release_blocked` не повторяется автоматически. Повторы transient не должны повторять немодифицируемые операции вслепую: каждый attempt начинает с чистого workdir и заново проходит Gate 2/3.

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

- **Lease sweep** (30 с): processing/validating с `lease_expires_at < now()` → worker_lost → retrying/failed; cancel_requested с истёкшим lease → cancelled.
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
