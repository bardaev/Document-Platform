# BACKUP_RESTORE.md — Резервное копирование и восстановление

Версия: 1.1 (ЭТАП 0, уточнения 2026-12-14). Принципы: Reliability-first, Recoverable. Бэкапы проверяемы; восстановление отрепетировано (restore drill) — иначе бэкап не считается существующим. **Offsite-копия обязательна** (Q-005/D-041): локальная копия не считается достаточной защитой от потери всего сервера.

---

## 1. Стратегия (три уровня)

Локальные механизмы — нативные средства PostgreSQL/ФС (D-022/D-023); удалённый уровень — restic (D-041, новая зависимость обоснована в ADR).

| Уровень | Назначение | Механизм | Обязательность |
|---------|------------|----------|----------------|
| **1. Локальный (хост)** | быстрое восстановление, PITR | daily dump + objects snapshot + WAL; weekly basebackup; monthly полный набор | обязательно |
| **2. Отдельный диск/NAS** | защита от отказа основного тома | копия наборов на отдельный физический диск или NAS (rsync/hardlink или restic-репозиторий на монтировании) | обязательно (целевая конфигурация) |
| **3. Удалённый (offsite)** | защита от потери всего сервера/площадки | **restic-репозиторий на другом хосте/удалённом хранилище**, клиентское шифрование до передачи | **обязательно** |

Механизмы уровня 1:

1. **PITR (физический)**: еженедельный `pg_basebackup` + непрерывное WAL-архивирование (`archive_mode=on`, `archive_timeout=300`). RPO ≤ 5 мин.
2. **Логический дамп**: ежедневный `pg_dump -Fc` (переносимость, частичное восстановление, страховка от логических ошибок). RPO 24 ч для этого механизма.
3. **Objects snapshot**: ежедневно rsync/hardlink инкрементальный снимок `objects/` (объекты неизменяемы ⇒ снимок консистентен без блокировок).
4. **Manifest + checksums** для каждого набора; верификация после создания.

Уровень 3 (restic, D-041): клиентское шифрование **AES-256-CTR + Poly1305 MAC** (шифрование перед передачей и при хранении), аутентифицированная целостность (`restic check`), дедупликация, prune по retention. Бэкенды: sftp / s3 / b2 / rest-server — **конкретное удалённое хранилище определяется на этапе развёртывания**. Репозиторий пополняется после верификации локального набора; включает db.dump/base, objects snapshot, manifest, WAL-сегменты. Ключ/пароль репозитория — секрет вне бэкапов с офлайн-копией (§8).

Плагины: пакеты хранятся как контент-адресуемые объекты (`plugin_versions.package_path` → objects) ⇒ покрыты snapshot-ом и offsite. Frontend/образы: пиннинг версий/digest ⇒ восстановимы из реестра образов. Настройки: в БД ⇒ покрыты дампом. Секреты: **вне бэкапов** — отдельная процедура администратора (§8).

## 2. Расписание и retention

| Набор | Расписание | Хранение | Путь/цель |
|-------|------------|----------|-----------|
| daily (dump + objects snapshot + manifest) | ежедневно 02:30 (окно низкой нагрузки) | 7 | `backups/daily/YYYY-MM-DD/` (уровень 1) |
| weekly (basebackup + dump + snapshot) | воскресенье 03:00 | 4 | `backups/weekly/YYYY-MM-DD/` |
| monthly (полный набор) | 1-е число 03:30 | 6 | `backups/monthly/YYYY-MM/` |
| WAL | непрерывно | от старейшего хранимого basebackup + запас | `backups/wal/` |
| manual / pre_update | по команде / перед обновлением | до явного удаления (pre_update — 7 дней) | `backups/manual/`, `backups/pre_update/` |
| **уровень 2 (диск/NAS)** | после верификации каждого набора | синхронно с уровнем 1 | отдельный диск/NAS-монтирование |
| **уровень 3 (offsite restic)** | после верификации каждого набора (ежедневно + weekly/monthly) | restic prune: 7 daily / 4 weekly / 6 monthly | удалённый репозиторий (sftp/s3/b2/rest) |

Retention-очистка — maintenance-задача после успешного нового бэкапа; удаление логируется. Том backups — отдельный раздел/диск; квота контролируется; переполнение → alert + очистка по retention, не остановка бэкапов молча. Offsite prune выполняется restic по той же политике; недоступность удалённого хранилища не останавливает локальные наборы (alert, R-20).

## 3. Состав набора и манифест

```
backups/daily/2026-12-14/
├── db.dump              # pg_dump -Fc
├── objects/             # rsync --link-dest=../<previous>/objects (hardlinks неизменённых)
├── manifest.json
└── backup.log
```

manifest.json:

```json
{
  "schema_version": 1,
  "backup_id": "uuid",
  "kind": "daily",
  "created_at": "2026-12-14T02:30:00Z",
  "db": {"dump_sha256": "...", "lsn": "0/1A2B3C4D", "pg_version": "17.x", "size_bytes": 12345678},
  "wal": {"from_segment": "...", "to_segment": "...", "archive_timeout_s": 300},
  "objects": {"count": 1234, "total_bytes": 987654321, "snapshot_method": "rsync-hardlink",
               "verified_sample_pct": 5},
  "plugins": {"count": 6, "versions": {"office-libreoffice": "1.0.0"}},
  "app": {"image_digests": {"api": "sha256:...", "worker": "sha256:..."}},
  "checksums": {"db.dump": "sha256:..."},
  "offsite": {"restic_snapshot_id": "...", "repository": "<remote>", "encrypted": true, "checked_at": "..."},
  "status": "completed"
}
```

## 4. Процедура бэкапа (maintenance job)

1. Admission: место на томе backups ≥ оценка (dump + новые объекты × 1.2); окно низкой нагрузки (scheduler может сдвинуть при пике).
2. `pg_dump -Fc` → db.dump; фиксация LSN (`pg_current_wal_lsn`).
3. (weekly/monthly) `pg_basebackup -Ft -z -X stream` → base.tar.gz.
4. rsync objects → snapshot с `--link-dest` предыдущего набора; `--delete` не используется против источника (только против устаревших snapshot-копий по retention).
5. manifest.json: checksums (sha256 дампа/base), counts, LSN, версии.
6. **Верификация**: sha256 дампа; `pg_restore --list` (читаемость); sampling 5% объектов — rehash; запись `backups.status=verified`, `verified_at`.
7. **Уровень 2**: копия верифицированного набора на отдельный диск/NAS; сверка checksums.
8. **Уровень 3 (offsite, обязательно)**: `restic backup` набора (dump/base/objects/manifest/WAL) в удалённый репозиторий (шифрование до передачи); `restic check` (целостность); запись `offsite` в manifest; `restic forget --prune` по retention. Ошибка offsite → alert critical + retry, локальный набор остаётся валидным.
9. События `backup.completed` / `backup.verified` / `backup.offsite_completed` (admin), аудит; при ошибке — `backup.failed` + notification critical.
10. Retention-очистка устаревших наборов и WAL старше старейшего basebackup (локально и offsite).

Идемпотентность: повторный запуск за ту же дату — no-op или новый manual-набор; частичный набор помечается failed и не участвует в retention как валидный. restic-задача исполняется в worker-maintenance с `GOMEMLIMIT=768MiB` (учтено в лимите контейнера, RESOURCE_MANAGEMENT.md §3).

## 5. Верификация и drill

- Авто-верификация после каждого бэкапа (§4.6) + `restic check` после offsite (§4.8).
- **Ежемесячный local restore drill** (maintenance, тестовый каталог/том): восстановление дампа в scratch-БД + проверка counts/schema; выборочный restore 10 объектов с rehash. Результат — событие + отчёт; провал drill → alert critical.
- **Ежеквартальный offsite restore drill**: восстановление из удалённого restic-репозитория в scratch (проверка доступности ключа, целостности, полноты); выборочный file-level restore + rehash. Провал → alert critical.
- `POST /backups/{id}/verify` — внеочередная проверка (локальная + offsite).
- Бэкап без успешной верификации не считается валидным для retention-очистки более старых наборов. Локальная копия без подтверждённой offsite-копии не считается достаточной защитой (требование Q-005).

## 6. Restore runbook

### 6.1 Полное восстановление (потеря хоста/тома)

1. Подготовить хост: Docker/compose, каталоги `/srv/document-platform/`, права (DEPLOYMENT.md).
2. Восстановить секреты (§8) — JWT/PG/Redis пароли должны совпадать с восстановленной БД (иначе ротация после старта); **ключ restic — из офлайн-копии**.
3. Objects: из последнего валидного snapshot уровня 1/2 → `objects/` (проверить выборочные sha256). **Если локальные уровни утрачены — `restic restore` из удалённого репозитория** (уровень 3).
4. PostgreSQL PITR:
   - развернуть последний weekly/monthly basebackup в PGDATA (локальный или из restic);
   - `restore_command` → `backups/wal/%f`; `recovery_target_time`/`recovery_target_lsn` (до точки сбоя); `recovery.signal`;
   - старт PG, дождаться консистентности, проверить timeline.
   - Альтернатива (логический): чистый PG + `pg_restore -Fc db.dump` (RPO 24 ч).
5. Плагины: пакеты уже в objects; Registry перечитает версии из БД; активация сохранена.
6. Старт сервисов (compose up), readiness.
7. Startup reconciliation + integrity_audit (RECOVERY.md §3/§7); regeneration metadata/ фоном.
8. Smoke: login, загрузка тестового файла, конвертация, скачивание, события, бэкап manual.
9. Аудит `backup.restore` + событие; отчёт админу.

### 6.2 File-level restore (повреждён/утерян объект)

1. Найти объект в manifest последнего набора (по sha256).
2. Скопировать файл из snapshot (уровень 1/2) или `restic restore --include <path>` (уровень 3) → `objects/ab/cd/<sha>`; rehash; `objects.verified_at=now()`.
3. Если строка objects отсутствует — восстановить транзакционно из manifest-метаданных (редкий случай; только с аудитом).
4. `files.scan_status` пересчитать (rescan), уведомить владельца.

### 6.3 Частичное восстановление БД (логическая ошибка)

`pg_restore` выборочных таблиц в scratch-БД → сверка → перенос исправленных строк транзакционно с аудитом. Полная перезапись production-БД дампом — только явное решение админа с pre_restore-бэкапом текущего состояния.

### 6.4 Восстановление после ошибочного обновления

См. UPDATE_MANAGEMENT.md §6: rollback образов + contract-совместимость; при разрушительной миграции — PITR до pre_update-точки (поэтому pre_update-бэкап обязателен).

## 7. Консистентность и гарантии

- Objects неизменяемы ⇒ snapshot не требует блокировок; файл, появившийся во время rsync, попадёт в следующий набор (или в текущий — безопасно).
- Дамп + LSN фиксируют точку БД; WAL покрывает разрыв до момента сбоя (PITR).
- Гонка «объект есть в БД, нет в snapshot»: восстанавливается из более нового набора или повторным promote из staging/quarantine (если жив); integrity_audit детектирует.
- restic-снапшот атомарен и аутентифицирован; частичная передача не создаёт валидный snapshot.
- Бэкап не удаляет и не изменяет исходные данные; retention удаляет только устаревшие наборы по политике.

## 8. Секреты и offsite (обязательный)

- Секреты (JWT, пароли БД/Redis, hook token, **restic key/password, offsite SSH-ключ**) **не включаются** в наборы. Администратор хранит их отдельно (менеджер паролей/офлайн-копия); процедура ротации после восстановления — DEPLOYMENT.md §8. Потеря ключа restic = потеря offsite-копии (R-19) ⇒ офлайн-копия обязательна, доступ к репозиторию проверяется в quarterly drill.
- **Offsite обязателен** (Q-005/D-041): удалённая копия на другом хосте/хранилище с шифрованием перед передачей и при хранении (restic, AES-256-CTR + Poly1305). Конкретное хранилище (sftp/s3/b2/rest) и адрес определяются на этапе развёртывания. Локальные копии (уровни 1–2) не заменяют удалённую.
- Шифрование at rest локальных томов: рекомендуется LUKS (уровень ОС); offsite шифруется restic независимо от LUKS.
- Доступ к backups: только сервисный uid/admin; публично не отдаётся никогда. Offsite-репозиторий доступен только maintenance-задаче с явным сетевым исключением (хост хранилища).

## 9. Мониторинг и алерты

- Метрики: last_success_age, duration, size, verified status, wal_archive_lag, **offsite_last_success_age, offsite_check_status, restic_repo_size**.
- Алерты: backup.failed (critical); last_success > 36 ч (critical); verify fail (critical); wal lag > 15 мин (warning); backups disk < 15% (warning); **offsite fail / lag > 36 ч (critical, R-20); restic check fail (critical); недоступность ключа/репозитория (critical, R-19)**.
- System Overview: статус последнего бэкапа (local + offsite), следующий запуск, результат local/offsite drill.

## 10. Тесты (этапы 20–21)

- Unit: manifest-схема (включая offsite-блок), retention-логика, идемпотентность запуска.
- Integration: полный цикл backup→verify→**offsite (restic backup+check)**→restore в scratch на тестовом окружении (реальные PG/Redis/FS + тестовый restic-репозиторий).
- Chaos: повреждение объекта → file-level restore (local и offsite); удаление WAL-сегмента → alert; переполнение тома backups; **недоступность удалённого хранилища → alert + локальные наборы продолжаются**; потеря ключа → drill детектирует.
- Drill-автоматизация: ежемесячный local + ежеквартальный offsite сценарий в CI/staging (TESTING.md).
- Критерий приёмки этапа 20: успешный автоматический local restore drill + offsite backup/check + подтверждённые RPO/RTO на тестовых данных. Этап 22: offsite-хранилище настроено, quarterly offsite drill выполнен.
