# RECOVERY.md — Восстановление после сбоев

Версия: 1.0 (ЭТАП 0). Принцип Recoverable. PostgreSQL — источник истины; всё остальное восстанавливаемо из него + бэкапов.

Целевые показатели (Personal Server, предварительные):
- **RPO ≤ 5 мин** (WAL archive_timeout=300 + непрерывное архивирование; BACKUP_RESTORE.md).
- **RTO ≤ 15 мин** для перезапуска хоста/сервисов; **≤ 2 ч** для полного восстановления из бэкапа (зависит от объёма objects).

---

## 1. Таксономия сбоев

| Сбой | Обнаружение | Влияние | Восстановление | Автоматизация |
|------|-------------|---------|----------------|---------------|
| Crash Worker / убийство процесса | lease expired (sweep 30 с), celery worker_lost | задача зависает в processing | sweep → retrying/failed; повторный dispatch; чистый workdir | авто (см. §2) |
| Зависание задачи (инструмент не отвечает) | soft/hard timeout | задача занимает слот | SIGTERM группы → SIGKILL → transient retry | авто |
| Crash API | healthcheck /healthz, restart policy | REST/WS недоступны; события копятся в outbox | docker restart; startup reconciliation; клиенты reconnect+catch-up | авто |
| PostgreSQL недоступен | readyz, ошибки подключения | запись невозможна; чтение деградирует | restart; при повреждении — PITR из basebackup+WAL | полуавто (runbook) |
| Redis недоступен/потерян | readyz, broker errors | dispatch/pubsub/rate-limit встают; **данные не теряются** | restart; rebuild подписок; повторный dispatch из PG; клиенты catch-up | авто |
| Disk full | disk free < 5%, PSI io | приём и конвертация блокируются | emergency pause; очистка work/staging/GC; расширение тома; alert | авто-пауза + ручной разбор |
| Потеря питания / рестарт хоста | старт сервисов | незавершённые задачи/загрузки | reconciliation; tus докачка; leases; WAL recovery PG | авто |
| Частичная загрузка / сироты staging | expiration 24 ч, orphan sweep | мусор на диске | очистка staging; сессии expired | авто |
| Повреждение объекта (SHA256 mismatch) | integrity_audit | файл недоступен достоверно | alert; file-level restore из бэкапа; scan_status=error | авто-детект + ручной restore |
| Потеря/дубль события | seq gap у клиента; published_at NULL | UI временно не обновлён | catch-up REST; relay повторяет unpublished; дедуп по id | авто |
| Crash/побег плагина | exit codes, sandbox violations | задача failed; версия плагина quarantined | alert; rollback версии; ручной разбор | авто-изоляция |
| Ошибка обновления | health-gates, canary | деградация сервиса | обычный rollback образов/миграций/плагина (UPDATE_MANAGEMENT §6); **для migration 0004/0005 — только §6.1/§4.1: fence остаётся, старая версия с write privileges не запускается** | полуавто |
| Потеря metadata/ (превью) | 404 превью, sweep | только UI-производные | регенерация фоновыми задачами | авто |
| ClamAV недоступен/ошибка (required) | clamd health fail, scan error | новые загрузки 503; файлы quarantined; конвертация запрещена (fail-closed) | retry scan; rescan после восстановления clamd; alert critical | авто-детект + авто-retry |
| Offsite-бэкап недоступен/ошибка | restic check/backup fail, lag > 36 ч | временное отсутствие удалённой копии; локальные наборы целы | alert critical; retry с backoff; quarterly offsite drill | авто-детект + retry |
| Перезапуск Resource Manager / Budget Manager | restart, persisted samples/settings | временная потеря динамики бюджета | консервативный старт из settings/samples, затем адаптация; dispatch gating и protective caps сохранены | авто |

### 1.1. Ошибка после migration 0004/0005 (D-048/D-049-O3)

Общий rollback `UPDATE_MANAGEMENT §6` для 0004/0005 не применяется. После commit ошибка rollout/readiness/частичный rollout: maintenance + ingress + принудительный DB ACL fence (`app_rw` без DML, `REVOKE INSERT/UPDATE/DELETE/TRUNCATE`, column DML, sequence write; `default_transaction_read_only` не fence) остаются активными; неполный новый rollout останавливается; старая версия не запускается с write privileges/обслуживанием; ошибка исправляется roll-forward новой версии с прохождением read-only readiness, проверкой `scan_history_verified=true=0`/count/ACL и точным восстановлением ACL (только после полного успеха). `alembic downgrade`/restore backup/rollback образов допустим только под сохранённым fence и как подготовка к повторному deployment новой версии/повторному backfill; он не снимает fail-closed ограничения и не выставляет legacy `scan_history_verified=true`. Детали — `UPDATE_MANAGEMENT §6.1`, architecture §19.3/§21.6, DATABASE §4. Ошибка до commit migration → транзакционный rollback, fence остаётся, старая версия с write privileges не запускается.

## 2. Lease sweep и worker_lost

Каждые 30 с (maintenance):

1. `SELECT id FROM jobs WHERE status IN ('processing','validating') AND lease_expires_at < clock_timestamp();` затем для каждого id в транзакции `SELECT j.* FROM jobs j WHERE j.id = :job_id FOR UPDATE;` (J; ordered job_id).
2. Для каждой: после J взять `A`: `SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a;` (текущая попытка; token — `a.lease_token` в `job_attempts`, колонки `jobs.lease_token` нет). Под J/A перечитать `jobs.status`, `jobs.lease_expires_at`, `a.lease_token`, `a.finished_at`; если lease всё ещё истёк и текущая A открыта: закрыть A (`finished_at=clock_timestamp(), status='failed', error={"code":"worker_lost"}`), attempts<max → `jobs.status='retrying'` (error.code=`worker_lost`, next_retry_at=backoff, очистить lease_owner/lease_expires_at) + outbox; иначе → `jobs.status='failed'` (закрыть A, очистить lease-поля); при отсутствии/закрытии A при активном status — anomaly fail-closed/alert, не менять новую попытку. Recovery не меняет строку, пока её держит Gate 2/Gate 3; ждёт освобождения J/A (только короткая tx open/hardlink или promote), затем перечитывает актуальные поля. Если lease продлён/attempt сменён до получения lock — recovery не трогает строку.
3. `cancel_requested` с истёкшим lease → `jobs.status='cancelled'`, закрыть текущую A (finished_at/status), очистить lease-поля; новый attempt/token не создаётся.
4. Осиротевшие workdir этих задач — очистка (задача будет перезапущена с чистого каталога).
5. > 3 lease expirations за 5 мин → alert critical (нестабильность Worker/хоста).

Heartbeat Worker: каждые 15 с продлевает lease на 60 с отдельным потоком. В короткой tx: `SELECT j.* FROM jobs j WHERE j.id = :job_id FOR UPDATE;` (J) → `SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a;` (A текущей попытки) → проверить `a.lease_token=:token`, `a.worker_id=:worker_id`, `j.status IN ('validating','processing')`, `j.lease_owner=:worker_id`, `j.lease_expires_at > clock_timestamp()`; затем условный UPDATE только lease-полей `jobs`:
```sql
UPDATE jobs j
SET lease_expires_at = clock_timestamp() + interval '60 seconds',
    heartbeat_at = clock_timestamp(), updated_at = clock_timestamp()
WHERE j.id = :job_id
  AND j.status IN ('validating','processing')
  AND j.lease_owner = :worker_id
  AND j.lease_expires_at > clock_timestamp()
  AND EXISTS (SELECT 1 FROM job_attempts a
              WHERE a.job_id = j.id AND a.attempt_no = j.attempts
                AND a.lease_token = :token AND a.worker_id = :worker_id
                AND a.finished_at IS NULL);
```
`jobs.lease_token` не существует и не используется. **Истёкший lease/нет A/чужой token не продлевается/не оживляется.** Если heartbeat не может продлить (0 строк/БД недоступна) — Worker считает lease потерянным, приостанавливает запуск новых шагов, очищает собственный workdir и завершает текущий subprocess безопасно (не пишет результат/события/attempts и не открывает новые входы без валидного lease). Stale Worker не меняет `jobs.status/error/attempts` и `job_attempts` (ни новую, ни старую попытку) — его отказ no-op (Gate 2/3 Case B); старый Worker не может изменить A нового attempt (все UPDATE A адресуются locked current A по `id/attempt_no/lease_token`).

## 3. Startup reconciliation

При старте `api`:
1. Проверка PG/Redis/FS (readyz), применение settings.
2. Захват advisory lock relay; повторная публикация unpublished outbox (идемпотентно).
3. Переподписка WS/SSE gateway на Redis-каналы.
4. Dispatch sweep: queued-задачи без прогресса > 5 мин → повторная диспетчеризация.

При старте `worker`:
1. Регистрация worker_id; проверка своих «зависших» lease (предыдущий incarnation) — sweep заберёт. Перед захватом нового lease/чтением проверять Gate 1/2/3 (`processing_allowed`, `J FOR UPDATE` → `A FOR UPDATE` текущей попытки `job_attempts(a.attempt_no = j.attempts, finished_at IS NULL)` → `a.lease_token`/lease/`clock_timestamp`, затем F/X/H/O); `jobs.lease_token` не существует.
2. Проверка sandbox-окружения (cgroup delegation mode, лимиты, workdir).
3. Готовность к приёму (prefetch 1). **В период stop-the-world migration 0004/0005 (§19.3) Worker стартует maintenance/readiness-only: не захватывает lease, не consume, не пишет; только readiness.**

При старте `tusd`: сессии в staging сверяются с upload_sessions; expired — termination.

## 4. Потеря Redis (полная)

Redis не хранит истину. Последствия и действия:

- Celery-сообщения в broker теряются → queued/processing задачи остаются в PG; Recovery повторно диспетчеризует queued (dispatch sweep) и забирает processing по lease sweep. Дедупликация результатов — по SHA256 и lease_token.
- Pub/sub теряется → gateway переподписывается; клиенты догоняют через REST `after_seq`.
- Rate-limit счётчики и ws-tickets сбрасываются → клиенты получают новые tickets; кратковременное ослабление лимитов допустимо (блокировки перебора — в PG, не теряются).
- Кэш settings/queries сбрасывается → перечитывается из PG.
- API в это время: чтение работает; создание задач принимается (outbox в PG), dispatch возобновится после восстановления Redis; при длительной недоступности — 503 на создание с понятной ошибкой.

Восстановление: restart Redis (AOF everysec для broker-БД минимизирует потери, но не является гарантией — истина в PG).

## 5. PostgreSQL сбой

- Кратковременная недоступность: API 503 на запись, retry-логика клиентов; Worker heartbeat не продлевает lease → задачи безопасно забираются sweep после восстановления.
- Повреждение данных: PITR — последний weekly basebackup + WAL до точки сбоя (BACKUP_RESTORE.md §6). Логический дамп — для частичного/переносимого восстановления.
- После восстановления БД: startup reconciliation + integrity_audit (FS ↔ БД).

## 6. Disk full / emergency

1. free < 10%: block новых загрузок/задач (admission), alert warning.
2. free < 5%: emergency — пауза dispatch всех семейств, остановка приёма, alert critical.
3. Авто-очистка безопасного: workdir терминальных задач, expired staging, metadata LRU, retention-очередь вне расписания.
4. Пользовательские данные (objects/trash) автоматически **не удаляются** сверх согласованной retention; ручное расширение тома или purge по явному решению.
5. После освобождения: пауза снимается гистерезисом (free > 12% в течение 5 мин).

## 7. Integrity audit

Периодически (еженедельно полный + ежедневный sampling 1%):

- objects: SHA256 на диске == БД; наличие файла для каждой строки; строка для каждого файла (сироты FS → отчёт, безопасная очистка после подтверждения).
- files: object_id существует; ref_count == числу ссылок (drift → транзакционная коррекция с аудитом).
- jobs: терминальные задачи без outputs при succeeded → alert (не должно происходить; инвариант).
- events: unpublished старше 10 мин → alert relay.
- Отчёт: событие `system.maintenance` + notification admin; расхождения пользовательских данных — только alert, без автоудаления.

## 8. Полная потеря хранилища

Порядок (runbook детально в BACKUP_RESTORE.md §6): секреты (включая ключ restic из офлайн-копии) → каталоги → objects из snapshot уровня 1/2 (при их утрате — `restic restore` из offsite-репозитория уровня 3) → PG PITR (basebackup локальный или из offsite) → плагины (пакеты-объекты) → старт сервисов → reconciliation → integrity_audit → smoke. Регенерация metadata/ — фоном.

## 9. Chaos-тесты (этап 21)

Сценарии (автоматизированные, на тестовом окружении):
1. kill -9 worker-office во время конвертации → задача retrying→succeeded, без дублей результатов.
2. kill api во время загрузки → tus докачка, файл ready.
3. Остановка Redis на 5 мин → накопление outbox, восстановление доставки, catch-up клиентов.
4. Заполнение диска до 96% → emergency pause, очистка, снятие паузы.
5. Повреждение объекта (flip байт) → integrity_audit детектирует, restore.
6. Зависание инструмента (sleep-заглушка в тестовом плагине) → timeout, kill, retry.
7. Дубль Celery-сообщения → идемпотентный no-op.
8. Обрыв WS → SSE fallback → polling; догон событий без потерь.
9. Остановка clamd (required) → новые загрузки 503, файлы quarantined, конвертация запрещена (fail-closed); после старта clamd → авто-rescan → ready → конвертация разрешена.
10. Недоступность offsite-репозитория → alert critical, локальные наборы продолжают создаваться; после восстановления — restic backup+check догоняет.

Дополнительные adaptive-сценарии (RESOURCE_MANAGEMENT.md §18): сторонняя ресурсоёмкая нагрузка → снижение запуска; исчезновение нагрузки → восстановление; CPU/memory/io pressure → реакции; перезапуск Resource Manager/Budget Manager → безопасный старт; недоступность PSI/метрик → консервативный fallback; работа в ограниченном контейнере; неизменность ограничений сторонних сервисов.

Критерий: ни один сценарий не приводит к потере пользовательских данных или невосстановимому состоянию; все алерты срабатывают.

## 10. Быстрый runbook (оператор)

| Симптом | Первые действия |
|---------|-----------------|
| Задачи висят в processing | System Resources → lease expirations; логи worker; restart worker; sweep заберёт |
| Очередь растёт, dispatch стоит | admission-состояние (disk/PSI/пауза); устранить причину; пауза снимется гистерезисом |
| UI не обновляется | WS/SSE статус; `/events?after_seq=`; Redis health; relay unpublished |
| Файл не скачивается | files.status/scan_status; quarantine-политика; integrity объекта |
| Бэкап не выполнялся > 36 ч | backup job логи; место на томе backups; ручной `POST /backups` |
| Файлы застряли в quarantined, конвертация запрещена | clamd health (required fail-closed); логи scan; restart clamav; авто-rescan/rescan после восстановления |
| Offsite-бэкап не выполнялся > 36 ч | restic check/backup логи; доступность удалённого хранилища и ключа; retry; локальные наборы целы |
| После обновления деградация | UPDATE_MANAGEMENT.md rollback; health-gates |
