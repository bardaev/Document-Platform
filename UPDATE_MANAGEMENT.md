# UPDATE_MANAGEMENT.md — Контролируемые обновления

Версия: 1.1 (ЭТАП 0, уточнения 2026-12-14). Принцип Maintainable. Автоматическое самообновление production **запрещено**; каждое применение — явная команда администратора с backup-first (включая обязательный offsite, D-041) и health-gates.

---

## 1. Что обновляется

| Артефакт | Механизм | Откат |
|----------|----------|-------|
| Образы сервисов (api/worker/frontend/caddy/tusd) | пиннинг версии+digest; compose pull/up | предыдущий digest |
| Схема БД | Alembic expand/contract | contract-обратимость / PITR |
| Плагины-конвертеры | staged install → canary → activate | переключение active_version |
| Инструменты конвертации (LibreOffice, Ghostscript, …) | пересборка образа worker с пиннингом + golden-регрессия | предыдущий образ |
| Зависимости Python/JS | lock-файлы, CI-аудит | предыдущий lock |
| Настройки (settings) | admin API + аудит | предыдущее значение (аудит-история) |

## 2. Версионирование и пиннинг

- Образы: `document-platform/<service>:<semver>` + digest; `latest` в production запрещён. Версия приложения — единый semver релиза; CHANGELOG.md обязателен.
- Зависимости: lock-файлы (uv/pip-tools lock, package-lock.json); обновления зависимостей — отдельный PR с CI-аудитом (pip-audit/npm audit) и тестами.
- Плагины: semver + `sdk_version` диапазон; версии запиннены в `plugin_versions`; rollback-история сохраняется.
- Совместимость: код релиза N работает со схемой N-1 на время rollout; frontend совместим с API N-1 (аддитивные изменения).

## 3. Процедура обновления приложения

```mermaid
graph TD
    A[check: новые версии/дайджесты] --> B[plan: состав изменений, миграции, риски]
    B --> C[pre_update backup + verify]
    C --> D[maintenance mode: пауза dispatch, drain задач]
    D --> E[Alembic upgrade head — expand]
    E --> F[rollout: worker → api → frontend/caddy]
    F --> G{health-gates: readyz, smoke, canary job}
    G -->|ok| H[снять maintenance, contract-миграции позже]
    G -->|fail| R[rollback: предыдущие образы + схема N-1]
    H --> I[аудит update.apply + событие + CHANGELOG]
    R --> I2[аудит update.rollback + alert]
```

Шаги:

1. **check** (`Update Manager.check_updates`): доступные версии образов/плагинов; отчёт админу (UI System Overview → update_available notification).
2. **plan**: список изменений, миграции (expand-only на этом шаге), оценка простоя, план отката. Админ подтверждает.
3. **pre_update backup**: обязательный полный набор (dump + snapshot + manifest), верификация + обязательная offsite-копия (restic backup+check, D-041). Без успешного локального бэкапа и offsite-копии обновление не начинается.
4. **maintenance mode**: Scheduler ставит dispatch на паузу; текущие задачи дренируются (или отменяются по подтверждению); загрузки принимаются (tus независим) или ставятся на паузу настройкой; UI показывает баннер обслуживания. **Ограничение:** для семантических миграций, меняющих доверие к истории файлов (0004/0005 File Manager, D-048/D-049-O3), этот общий шаг недостаточен: загрузки не принимаются, старые API/tusd/hooks/workers/scanner/recovery/preview должны быть остановлены до миграции — только специальная stop-the-world процедура §4.1 и `docs/architecture/STAGE_5_4_FILE_MANAGER_ARCHITECTURE.md` §19.3/§21.6.
5. **Миграции**: `alembic upgrade head` (expand). Разрушительные (contract) миграции — отдельным шагом после подтверждения стабильности (≥24 ч), с бэкапом.
6. **Rollout**: worker-контейнеры → api → scheduler → caddy/frontend. Поочерёдно, с readiness-проверкой каждого.
7. **Health-gates**: `/readyz` всех сервисов; smoke (login, upload, convert canary, download, events); canary-конвертация эталонного документа с QA pass; отсутствие роста ошибок 5 мин.
8. **Снятие maintenance**: dispatch возобновляется, backlog дренируется с контролем PSI.
9. **Фиксация**: аудит `update.apply`, событие, CHANGELOG, метка версии в System Overview.

## 4. Политика миграций (expand/contract)

- **Expand**: новые таблицы/nullable-колонки/индексы (CONCURRENTLY)/enum ADD VALUE. Код пишет в старое и новое (dual-write) при необходимости backfill.
- **Backfill**: батчами, идемпотентно, под контролем нагрузки; прогресс виден админу. **Исключение — семантический backfill 0004/0005 File Manager:** требует stop-the-world write fence/остановки всех старых writers/табличной блокировки/проверки `scan_history_verified=true=0` и отдельного runbook (§4.1; architecture §19.3), не выполняется rolling-обновлением.
- **Contract**: удаление старых колонок/таблиц только после: код N+1 не читает старое ≥24 ч стабильности + бэкап + явное подтверждение. Contract-миграции обратимы по возможности; необратимые — только с PITR-планом.
- Запрещено: миграция, ломающая код предыдущей версии, до завершения rollout; длинные ACCESS EXCLUSIVE блокировки на горячих таблицах без окна.
- Проверка миграций в CI: clean upgrade, upgrade с предыдущей версии на копии данных, downgrade (TESTING.md §6).

### 4.1. Особый случай: migration 0004/0005 File Manager (D-048/D-049-O3)

Обычная процедура §3 (uploads принимаются/опция паузы, rolling `worker → api`, миграция до полного rollout) для 0004/0005 **недопустима**: старый API/worker/scanner/tusd-hook могут после backfill создать `scan_history_verified=true` по `DEFAULT` или изменить `scan_status` без `infected_at`, нарушив постоянный блок. Применяется только stop-the-world runbook (полный текст и fail-safe — architecture §19.3, acceptance — §21.6):

1. Preflight/backup (`pre_update` локально+offsite, проверка, утверждённая миграция); зафиксировать revision/количество `files`.
2. Maintenance mode + глобальный write fence: `system.maintenance` (dispatch paused, uploads paused, processing paused, writes blocked) **и** закрытие mutating ingress Caddy; не полагаться на то, что старый код уважает флаг.
3. Остановить/выключить **все** старые file-mutating API-инстансы, tusd и upload hooks (pre-create/pre-finish/post-finish/post-terminate), API background (Event Relay), отключить авто-рестарт/rolling старых образов.
4. Остановить `scheduler`/Beat, все Workers всех очередей (включая maintenance: scanner/rescan, GC, cleanup, preview/thumbnail, recovery/lease sweep, retry sweep), остановить preview/upload-finish; drain/terminate in-flight.
5. Подтвердить quiescence: нет старых процессов/авто-рестарта; в `pg_stat_activity` нет старых `app_rw`/writer-сессий; завершить остаточные; включить DB write fence `ALTER ROLE app_rw SET default_transaction_read_only = on` (миграция — `app_migrator`), проверить `transaction_read_only=on` новым подключением; без эквивалентной доказанной изоляции не мигрировать.
6. Выполнить `alembic upgrade` одной транзакцией: `LOCK TABLE files, folders IN ACCESS EXCLUSIVE MODE`, DDL/backfill всех legacy строк `scan_history_verified=false`, `infected_at` только для `scan_status='infected'`; до commit проверить `count(scan_history_verified=true)=0` и неизменность count `files`; иначе rollback.
7. После commit проверить head/схему/count/`true=0`; любая новая строка/`true` → fence остаётся, rollout/resume запрещены, исправлять только fail-closed backfill (не `true`) или restore backup.
8. Развернуть все новые образы (API все реплики, tusd/hooks, scheduler, все worker-семейства/scanner/cleanup/preview/recovery) без overlap old/new, в maintenance/paused readiness-only (без lease/consume/upload/scan-записи); `app_rw` read-only остаётся активным на время rollout и readiness (readiness read-only) и снимается только на шаге 10 после полного успеха readiness при сохранённом maintenance fence.
9. Проверить readiness каждого компонента/версии/digest, hooks/scanner/ClamAV, worker readiness без lease/consume, `true=0`/count неизменны, read-only smoke; любой partial rollout/ошибка → fence не снимать.
10. Только после полного успеха снять DB barrier `ALTER ROLE app_rw RESET default_transaction_read_only` при сохранённом maintenance fence, затем снять maintenance/write fence и открыть ingress; включить uploads/scan/dispatch/workers; проверить smoke новым кодом; legacy queued jobs завершаются `failed release_blocked` без чтения/outputs.

Fail-safe/rollback: ошибка на любом шаге оставляет maintenance/write fence; migration rollback до commit не оставляет полей/backfill; после commit downgrade/restore backup не запускает старый API с записью и **никогда** не выставляет legacy `scan_history_verified=true`; partial rollout/readiness failure не снимает fence; возобновление записи только при полном rollout новой версии. `DEFAULT true` не является доказательством истории. Аудит `update.apply`/`update.rollback` и CHANGELOG обязательны.

## 5. Обновления плагинов (staged)

1. Админ загружает новую версию пакета (`POST /plugins/{name}/update`) → SHA256 verify + валидация манифеста + security checklist (PLUGIN_SDK.md §9). Статус `installed` рядом с активной.
2. **Canary**: тестовая конвертация новой версией в sandbox на эталонных фикстурах; QA pass; мониторинг sandbox-нарушений.
3. Явное подтверждение админа → транзакционное переключение `active_version_id`; новые задачи маршрутизируются новой версией; текущие завершаются старой.
4. События `plugin.updated`/`activated`, аудит; health-мониторинг 24 ч.
5. **Rollback**: переключение на предыдущую версию (одна транзакция); версия-нарушитель → `quarantined` + alert; разбор причин.
6. Автоматическое обновление плагинов запрещено; «latest» не используется.

## 6. Rollback приложения

1. Триггер: провал health-gates, рост ошибок, деградация качества (golden-регрессия), решение админа.
2. Шаги: maintenance mode → предыдущие digest образов → `alembic downgrade` к совместимой ревизии (если expand-миграции не требуют отката — код N-1 совместим со схемой N, откат схемы не нужен) → readiness/smoke → снятие maintenance.
3. Если миграция была разрушительной (contract выполнен) — PITR до pre_update-точки (BACKUP_RESTORE.md §6.4); поэтому contract откладывается.
4. Аудит `update.rollback`, alert, отчёт причин; версия помечается проблемной в реестре релизов.

## 7. Maintenance mode

- Состояние в settings (`system.maintenance`): dispatch paused, uploads paused (опция), баннер UI, WS-событие `system.maintenance`.
- Выход: явная команда или завершение процедуры обновления; автоматический выход по таймауту (напр. 2 ч) с alert — защита от «забытого» режима.
- В maintenance доступны: чтения, админ-эндпоинты, бэкапы; создание задач — 503 `service_unavailable` с Retry-After.

## 8. Обновления инструментов конвертации

- Версии инструментов пиннятся в образе worker (apt/бинарники с checksum).
- Обновление = пересборка образа → **golden-регрессия всего корпуса** (качество не должно деградировать за допуски) → canary → rollout worker-семейства.
- Критические CVE (Ghostscript, LibreOffice, ImageMagick и т.д.) — приоритетное обновление по той же процедуре с ускоренным окном; pip-audit/npm audit/trivy в CI блокируют релиз с критическими уязвимостями.

## 9. Уведомления и аудит

- `update_available` (info) — при появлении новой версии (проверка по расписанию, без автоприменения).
- `update.apply` / `update.rollback` (аудит + событие + notification admin).
- Все шаги процедуры логируются с request_id/update_id; отчёт обновления доступен в System Overview.

## 10. Тесты (этапы 20–22)

- Unit: plan/validate update, maintenance-переходы, plugin staged-логика.
- Integration: полный цикл обновления на тестовом окружении (expand → rollout → gates → contract); rollback-сценарии (провал gates, несовместимая миграция).
- Golden-регрессия при смене версий инструментов (обязательный gate).
- Chaos: обновление при активных задачах (drain/cancel), прерванное обновление (незавершённый rollout → reconciliation).
- Критерий: обновление и откат выполняются по runbook без потери данных; время простоя в пределах заявленного окна.
