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

1. Транзакция PostgreSQL: `INSERT jobs(...)` + `INSERT job_inputs` + `INSERT events(type='job.dispatch', published_at=NULL)` — **одна транзакция**.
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
    validating --> failed: validation/unsupported (без повтора)
    validating --> cancel_requested: cancel API
    processing --> succeeded: результат + QA verdict != fail
    processing --> failed: permanent/quality_failed
    processing --> retrying: transient/resource ошибка, attempts < max
    processing --> cancel_requested: cancel API
    retrying --> queued: next_retry_at наступил (backoff)
    retrying --> cancel_requested: cancel API
    cancel_requested --> cancelled: worker подтвердил остановку / sweep
    failed --> queued: ручной retry API (новая попытка)
    cancelled --> queued: ручной retry API
    succeeded --> [*]
    failed --> [*]
    cancelled --> [*]
```

Таблица переходов (кто, условие, побочные эффекты — все в одной транзакции с outbox-событием `job.status_changed`):

| Из | В | Инициатор | Условие/эффект |
|----|---|-----------|----------------|
| queued | validating | Worker | `UPDATE ... WHERE status='queued'` (атомарный захват), lease, attempt++ |
| validating | processing | Worker | входные файлы ready, размер/формат ok, admission re-check |
| validating | failed | Worker | ошибка валидации/unsupported; retryable=false |
| processing | succeeded | Worker | outputs promote + QA verdict pass/warn; finished_at |
| processing | failed | Worker | permanent/quality_failed; error jsonb |
| processing | retrying | Worker | transient/resource; next_retry_at = now + backoff |
| retrying | queued | Scheduler | next_retry_at ≤ now; повторный dispatch |
| queued/validating/processing/retrying | cancel_requested | API | cancel_requested_at; для processing — сигнал Worker |
| cancel_requested | cancelled | Worker/Sweep | subprocess остановлен, workdir очищен; для queued — немедленно sweep-ом |
| failed/cancelled | queued | API (retry) | явная команда пользователя; attempts не сбрасывается, новая попытка |
| processing/validating | retrying/failed | Recovery sweep | lease истёк (worker_lost): attempts<max → retrying, иначе failed |

Инварианты:

- Переходы выполняет **только Job Manager** (сервисный слой), атомарным `UPDATE ... WHERE status=<ожидаемый> RETURNING`; 0 строк ⇒ конфликт, повторное чтение.
- Терминальные статусы неизменяемы, кроме явного ручного retry (failed/cancelled → queued).
- Каждый переход пишет `events(job.status_changed)` в той же транзакции; `job.progress` — отдельное событие с троттлингом ≤1/с.
- `succeeded` возможен только с записанными outputs и Quality Report (verdict pass или warn; fail ⇒ failed).

## 4. Идемпотентность и leases

- **Создание**: `Idempotency-Key` (unique per owner) защищает от дублей при ретраях клиента.
- **Доставка**: Celery at-least-once (acks_late + visibility_timeout). Повторное сообщение для той же задачи безопасно: Worker делает атомарный захват `WHERE status='queued'`; если статус уже processing/succeeded — no-op (ack).
- **Lease**: при захвате Worker пишет `lease_owner`, `lease_expires_at = now()+60s`, создаёт `job_attempts` с `lease_token`. Heartbeat каждые 15 с продлевает lease (отдельный поток/гринлет, не блокируется конвертацией). Запись результата/статуса проверяет `lease_token` — «зомби»-Worker с истёкшим lease не может перезаписать состояние.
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
| `unsupported` | нет маршрута конвертации | нет |
| `transient` | таймаут subprocess, временный сбой инструмента, OOM-kill дочернего процесса | да |
| `resource` | admission re-check fail, диск/память | да, с увеличенным backoff |
| `permanent` | внутренняя ошибка плагина, несовместимость | нет |
| `quality_failed` | QA verdict=fail | нет (детерминированный результат) |
| `worker_lost` | lease истёк, Worker убит | да, если attempts<max |
| `cancelled` | отмена | нет |

Политика: `max_attempts=3` (OCR: 2 — дорогие задачи), backoff `30с × 2^(attempt-1) + jitter(0..10с)`, cap 15 мин. `retrying` → Scheduler переводит в queued по `next_retry_at`. Ручной retry всегда доступен для failed/cancelled (аудит). Повторы transient не должны повторять немодифицируемые операции вслепую: каждый attempt начинает с чистого workdir.

## 7. Отмена

1. API `POST /jobs/{id}/cancel`: транзакция статус → `cancel_requested` + outbox; для queued/retrying — Sweep немедленно переводит в `cancelled` (задача ещё не исполняется; диспетчеризованное сообщение будет no-op).
2. Для processing: Worker проверяет флаг между шагами конвейера и в heartbeat-цикле; cooperatively останавливает subprocess (SIGTERM процесс-группе → 5 с → SIGKILL), очищает workdir, переход `cancelled`.
3. Если Worker мёртв: lease sweep переводит `cancel_requested` → `cancelled` после истечения lease.
4. Частичные результаты отменённой задачи не публикуются (workdir удаляется); уже promote-нутые объекты (редкий случай многошагового конвейера) помечаются и убираются GC.
5. Batch cancel: отменяются все незавершённые дети; parent → cancelled когда все дети терминальны.

## 8. Batch processing (parent/child)

- `POST /batches`: parent `type=batch, family=maintenance` (агрегация), дети `type=convert` с `parent_id`, каждый со своим Idempotency-Key = `batch_id:item_index`.
- Политика `on_error`: `continue` (default) — остальные дети продолжают; `fail_fast` — при первом failed остальные queued-дети отменяются.
- Статус parent вычисляется транзакционно при терминализации каждого ребёнка: все succeeded → succeeded; есть failed и политика continue → succeeded с `quality_verdict=warn` и сводкой (частичный успех отражается в payload, не новым статусом — статусы фиксированы); все cancelled → cancelled; fail_fast с failed → failed.
- События: `batch.progress` (done/total, троттлинг), `batch.completed` (сводка). Прогресс parent = среднее прогресса детей.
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
- **Retry sweep**: retrying с `next_retry_at ≤ now()` → queued + dispatch.
- **Startup reconciliation** (api/worker при старте): сверка своих in-flight задач, переподписка Redis, повторный dispatch потерянного; осиротевшие workdir — очистка.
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
