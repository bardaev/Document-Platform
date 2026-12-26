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

**Важно:** ветка `R` (rollback) на схеме относится к обычным релизам; для migration 0004/0005 File Manager она заменена специальной политикой §6.1 (старая версия не запускается с write privileges/обслуживанием, fence/ACL остаётся).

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

1. Preflight/backup (`pre_update` локально+offsite, проверка, утверждённая миграция); зафиксировать revision/количество `files`; проверить роли/ownership/членство/гранты: `app_rw`/`app_ro`/`backup` NOSUPERUSER/NOCREATEDB/NOCREATEROLE/NOBYPASSRLS, не владеют таблицами/последовательностями/функциями/схемой, не члены `app_migrator`/владельца, не имеют DML через `PUBLIC`/наследование; runtime-сервисы **не имеют** `DP_DB_MIGRATOR_*`/секрета `app_migrator_password`/доступа к `app_migrator` (текущее монтирование в compose api — обязательный дефект: удалить/ротировать до fence); `app_migrator` сохраняет DDL/DML и используется только migration job/оператором. Нарушение → abort до fence.
2. Maintenance mode + ingress fence: `system.maintenance` (dispatch paused, uploads paused, processing paused, writes blocked) **и** закрытие mutating ingress Caddy; не полагаться на то, что старый код уважает флаг.
3. Остановить/выключить **все** старые file-mutating API-инстансы (все реплики), tusd и upload hooks (pre-create/pre-finish/post-finish/post-terminate), API background (Event Relay), отключить авто-рестарт/rolling старых образов.
4. Остановить `scheduler`/Beat, все Workers всех очередей (включая maintenance: scanner/rescan, GC, cleanup, preview/thumbnail, recovery/lease sweep, retry sweep), остановить preview/upload-finish; drain/terminate in-flight; убедиться, что новые задачи/upload-finish не выполняются.
5. Подтвердить quiescence и включить **принудительный DB ACL write fence**: нет старых процессов/авто-рестарта; в `pg_stat_activity` нет старых runtime-сессий (`app_rw` и др.) — завершить остаточные `pg_terminate_backend`; зафиксировать ACL-снимок; от имени владельца/DBA (`postgres`/владелец `app_migrator`, не runtime) выполнить `REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON ALL TABLES IN SCHEMA public FROM app_rw`; `REVOKE USAGE, SELECT, UPDATE ON ALL SEQUENCES IN SCHEMA public FROM app_rw`; отдельно отозвать **column-level** DML-гранты (например `events.UPDATE(published_at)` — табличный REVOKE их не покрывает), DML у `PUBLIC`/иных наследуемых ролей, `EXECUTE` у write-capable `SECURITY DEFINER` функций (или abort); проверить `has_table_privilege`/`has_column_privilege`/`has_sequence_privilege`/`has_function_privilege` = false для DML у `app_rw`, `app_rw` не owner/member `app_migrator`, `SET ROLE app_migrator`/`SET SESSION AUTHORIZATION`/`ALTER ROLE app_rw` запрещены; реальным подключением `app_rw` проверить `SET default_transaction_read_only=off; INSERT/UPDATE/DELETE/TRUNCATE`/`nextval` → `42501 permission denied`. `ALTER ROLE app_rw SET default_transaction_read_only=on` — **только дополнительный предохранитель**, не fence (сессия может сбросить); не полагаться на него. Без доказанной ACL-блокировки миграцию не начинать.
6. Выполнить `alembic upgrade` под `app_migrator` одной транзакцией (CLI оператора, не auto-migrate): `LOCK TABLE files, folders IN ACCESS EXCLUSIVE MODE`, DDL/backfill всех legacy строк `scan_history_verified=false`, `infected_at` только для `scan_status='infected'`; **`CREATE TABLE trash_batches`/последовательности и `ALTER DEFAULT PRIVILEGES` могут выдать DML `app_rw` — в той же tx после DDL/грантов повторно выполнить ACL-revoke на ALL TABLES/SEQUENCES/колонки включая новые объекты**, зафиксировать intended post-migration ACL для восстановления; до commit проверить `count(scan_history_verified=true)=0`, неизменность count `files`, `has_*` DML=false для всех таблиц/колонок/последовательностей включая `trash_batches`; иначе rollback/abort.
7. После commit проверить head/схему/count/`true=0` и повторно ACL-fence (включая новые объекты); любая новая строка/`true`/лишний DML-грант → fence остаётся, rollout/resume запрещены, исправлять только fail-closed backfill (не `true`) или restore backup под fence.
8. Развернуть все новые образы (API все реплики, tusd/hooks, scheduler, все worker-семейства/scanner/cleanup/preview/recovery) без overlap old/new, в maintenance/paused readiness-only (без lease/consume/upload/scan-записи); **`app_rw` остаётся без DML-грантов (SELECT/USAGE schema только)** — readiness проверяется read-only; любая попытка записи новой версии на старте должна получать `42501`, не маскироваться и не требовать временных грантов; runtime-сервисы не имеют доступа к `app_migrator`.
9. Проверить readiness каждого компонента/версии/digest, hooks/scanner/ClamAV, worker readiness без lease/consume, `true=0`/count неизменны, ACL DML=false (все таблицы/колонки/последовательности, включая `trash_batches`), старых сессий нет, read-only smoke; любой partial rollout/ошибка → maintenance/ACL-fence не снимать, DML не восстанавливать.
10. Только после полного успеха шага 9: убедиться, что старые образы не могут быть подняты; **точно восстановить DML-гранты `app_rw` из intended ACL snapshot** (доменные таблицы включая `trash_batches` — SELECT/INSERT/UPDATE/DELETE; `audit_log` без UPDATE/DELETE; `events` без DELETE и только column-level `UPDATE(published_at)`; последовательности USAGE/SELECT/UPDATE; `app_ro`/`backup` — только SELECT; без DDL/ownership/членства/лишних грантов), проверить `has_*` соответствует снимку (исключения audit/events сохранены); ошибка/частичный grant → ACL-fence/maintenance остаётся, resume запрещён. Затем `ALTER ROLE app_rw RESET default_transaction_read_only` (если использовался как предохранитель), атомарно снять maintenance/write fence и открыть ingress; включить uploads/scan/dispatch/workers; проверить smoke новым кодом; legacy queued jobs завершаются `failed release_blocked` без чтения/outputs.

Fail-safe/rollback: ошибка на любом шаге оставляет maintenance + ACL-fence; migration rollback до commit не оставляет полей/backfill/прав у `app_rw`; после commit `downgrade`/restore backup/rollback образов не запускает старый API с записью/обслуживанием и **никогда** не выставляет legacy `scan_history_verified=true`; partial rollout/readiness failure не снимает fence и не восстанавливает DML; возобновление только при полном rollout новой версии и успешном восстановлении ACL. `DEFAULT true` не является доказательством истории. Специальная rollback-политика после commit — §6.1. Аудит `update.apply`/`update.rollback` и CHANGELOG обязательны.

## 5. Обновления плагинов (staged)

1. Админ загружает новую версию пакета (`POST /plugins/{name}/update`) → SHA256 verify + валидация манифеста + security checklist (PLUGIN_SDK.md §9). Статус `installed` рядом с активной.
2. **Canary**: тестовая конвертация новой версией в sandbox на эталонных фикстурах; QA pass; мониторинг sandbox-нарушений.
3. Явное подтверждение админа → транзакционное переключение `active_version_id`; новые задачи маршрутизируются новой версией; текущие завершаются старой.
4. События `plugin.updated`/`activated`, аудит; health-мониторинг 24 ч.
5. **Rollback**: переключение на предыдущую версию (одна транзакция); версия-нарушитель → `quarantined` + alert; разбор причин.
6. Автоматическое обновление плагинов запрещено; «latest» не используется.

## 6. Rollback приложения

**Для migration 0004/0005 File Manager общий порядок ниже не применяется — только специальная политика §6.1.**

1. Триггер: провал health-gates, рост ошибок, деградация качества (golden-регрессия), решение админа.
2. Шаги: maintenance mode → предыдущие digest образов → `alembic downgrade` к совместимой ревизии (если expand-миграции не требуют отката — код N-1 совместим со схемой N, откат схемы не нужен) → readiness/smoke → снятие maintenance.
3. Если миграция была разрушительной (contract выполнен) — PITR до pre_update-точки (BACKUP_RESTORE.md §6.4); поэтому contract откладывается.
4. Аудит `update.rollback`, alert, отчёт причин; версия помечается проблемной в реестре релизов.


### 6.1. Rollback после migration 0004/0005 File Manager (исключение из §6)

**Общий §6 (предыдущие образы + `alembic downgrade` + снятие maintenance) к migration 0004/0005 без изменений не применяется.** После того как 0004/0005 committed, схема содержит постоянные маркеры `infected_at`/`scan_history_verified`; предыдущая версия приложения их не знает, создаёт новые `files` с `DEFAULT true`, может выставить clean без `infected_at`, а `alembic downgrade` удаляет/теряет поля и fail-closed ограничения. Запуск старой версии с write privileges/обслуживанием пользовательского трафика после backfill запрещён — это обошло бы D-049-O3.

При ошибке после commit (сбой rollout/readiness, частичный rollout, инцидент):
1. **Fence остаётся активным:** maintenance + ingress + принудительный DB ACL fence (`app_rw` без INSERT/UPDATE/DELETE/TRUNCATE/column DML/sequence write; см. §4.1). DML-гранты не восстанавливаются до полного успеха новой версии.
2. **Остановить неполный rollout** новых компонентов; старые образы не запускать для записи/обслуживания (на периметре только maintenance-заглушка/readiness новых инстансов); runtime-контейнеры не получают `app_migrator`-секрет.
3. **Разрешённые действия:** устранить причину и выполнить **roll-forward новой версии** (все API/workers/hooks/scanner/scheduler), пройти readiness под SELECT-only `app_rw`, проверить `scan_history_verified=true=0`/count/ACL, затем восстановить ACL по intended snapshot и снять fence (§4.1). Для расследования допустим read-only мониторинг/бэкап; новые uploads/scan/dispatch/processing запрещены.
4. **Downgrade/backup restore** (`alembic downgrade`, PITR/pre_update restore, rollback образов) допустим только при сохранённом maintenance + ingress + ACL-fence и только как **подготовка к повторному развёртыванию новой версии/повторному stop-the-world backfill**. Он не является основанием для автоматического resume и не снимает fail-closed ограничения: после restore нужно повторить §4.1 с новой версией; старая версия не получает write privileges. Восстановление backup/схемы не должно выставлять legacy `scan_history_verified=true` или объявлять legacy verified.
5. **Ошибка до commit migration:** транзакционный rollback схемы/backfill; fence остаётся; старая версия не запускается с write privileges; повторить §4.1 или выполнить rollback образа только как подготовку к повторному развёртыванию по согласованной процедуре (без возврата DML старой версии до решения владельца).
6. **Запрещено:** автоматический `alembic downgrade`/запуск старой версии по общему §6; снятие maintenance/write fence/ACL-revoke до подтверждения совместимости версии и схемы; возврат DML-грантов старой версии; выставление `scan_history_verified=true` legacy-строкам; force push/скрытие инцидента. Аудит `update.rollback`/incident, alert, отчёт причин; версия помечается проблемной.

## 7. Maintenance mode

- Состояние в settings (`system.maintenance`): dispatch paused, uploads paused (опция), баннер UI, WS-событие `system.maintenance`.
- Выход: явная команда или завершение процедуры обновления; автоматический выход по таймауту (напр. 2 ч) с alert — защита от «забытого» режима. **Исключение:** после начала stop-the-world migration 0004/0005 и при любом сбое/partial rollout автоматический выход по таймауту запрещён; снятие maintenance — только явной командой после полного успеха §4.1/§6.1 и восстановления ACL.
- В maintenance доступны: чтения, админ-эндпоинты, бэкапы; создание задач — 503 `service_unavailable` с Retry-After. **Для stop-the-world migration 0004/0005** доступны только read-only health/maintenance-заглушка и read-only мониторинг/бэкап; любые admin-мутации/доменная запись запрещены (ACL fence у `app_rw`), старые writer'ы не запускаются.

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
