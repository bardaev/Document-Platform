# BACKUP_RESTORE.md — Резервное копирование и восстановление

Версия: 1.0 (ЭТАП 0). Принципы: Reliability-first, Recoverable. Бэкапы проверяемы; восстановление отрепетировано (restore drill) — иначе бэкап не считается существующим.

---

## 1. Стратегия

Два взаимодополняющих механизма (оба — нативные средства PostgreSQL/ФС, новых технологий не вводится, D-022/D-023):

1. **PITR (физический)**: еженедельный `pg_basebackup` + непрерывное WAL-архивирование (`archive_mode=on`, `archive_timeout=300`). RPO ≤ 5 мин.
2. **Логический дамп**: ежедневный `pg_dump -Fc` (переносимость, частичное восстановление, страховка от логических ошибок). RPO 24 ч для этого механизма.
3. **Objects snapshot**: ежедневно rsync/hardlink инкрементальный снимок `objects/` (объекты неизменяемы ⇒ снимок консистентен без блокировок).
4. **Manifest + checksums** для каждого набора; верификация после создания.

Плагины: пакеты хранятся как контент-адресуемые объекты (`plugin_versions.package_path` → objects) ⇒ покрыты snapshot-ом. Frontend/образы: пиннинг версий/digest ⇒ восстановимы из реестра образов. Настройки: в БД ⇒ покрыты дампом. Секреты: **вне бэкапов** — отдельная процедура администратора (§8).

## 2. Расписание и retention

| Набор | Расписание | Хранение | Путь |
|-------|------------|----------|------|
| daily (dump + objects snapshot + manifest) | ежедневно 02:30 (окно низкой нагрузки) | 7 | `backups/daily/YYYY-MM-DD/` |
| weekly (basebackup + dump + snapshot) | воскресенье 03:00 | 4 | `backups/weekly/YYYY-MM-DD/` |
| monthly (полный набор) | 1-е число 03:30 | 6 | `backups/monthly/YYYY-MM/` |
| WAL | непрерывно | от старейшего хранимого basebackup + запас | `backups/wal/` |
| manual / pre_update | по команде / перед обновлением | до явного удаления (pre_update — 7 дней) | `backups/manual/`, `backups/pre_update/` |

Retention-очистка — maintenance-задача после успешного нового бэкапа; удаление логируется. Том backups — отдельный раздел/диск (рекомендация), квота контролируется; переполнение → alert + очистка по retention, не остановка бэкапов молча.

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
7. События `backup.completed` / `backup.verified` (admin), аудит; при ошибке — `backup.failed` + notification critical.
8. Retention-очистка устаревших наборов и WAL старше старейшего basebackup.

Идемпотентность: повторный запуск за ту же дату — no-op или новый manual-набор; частичный набор помечается failed и не участвует в retention как валидный.

## 5. Верификация и drill

- Авто-верификация после каждого бэкапа (§4.6).
- **Ежемесячный restore drill** (maintenance, тестовый каталог/том): восстановление дампа в scratch-БД + проверка counts/schema; выборочный restore 10 объектов с rehash. Результат — событие + отчёт; провал drill → alert critical.
- `POST /backups/{id}/verify` — внеочередная проверка.
- Бэкап без успешной верификации не считается валидным для retention-очистки более старых наборов.

## 6. Restore runbook

### 6.1 Полное восстановление (потеря хоста/тома)

1. Подготовить хост: Docker/compose, каталоги `/srv/document-platform/`, права (DEPLOYMENT.md).
2. Восстановить секреты (§8) — JWT/PG/Redis пароли должны совпадать с восстановленной БД (иначе ротация после старта).
3. Objects: rsync из последнего валидного snapshot → `objects/` (проверить выборочные sha256).
4. PostgreSQL PITR:
   - развернуть последний weekly/monthly basebackup в PGDATA;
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
2. Скопировать файл из snapshot → `objects/ab/cd/<sha>`; rehash; `objects.verified_at=now()`.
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
- Бэкап не удаляет и не изменяет исходные данные; retention удаляет только устаревшие наборы по политике.

## 8. Секреты и offsite

- Секреты (JWT, пароли БД/Redis, hook token) **не включаются** в наборы. Администратор хранит их отдельно (менеджер паролей/офлайн-копия); процедура ротации после восстановления — DEPLOYMENT.md §8.
- Offsite (optional, Q-005): rsync over SSH наборов на удалённый хост/NAS по расписанию после верификации; ключ SSH — секрет; шифрование канала — SSH. Приложение-шифратор (restic и т.п.) в v1 не вводится; при необходимости — отдельный ADR.
- Шифрование at rest: рекомендуется LUKS на томе хранилища/бэкапов (уровень ОС, без новых технологий платформы).
- Доступ к backups: только сервисный uid/admin; публично не отдаётся никогда.

## 9. Мониторинг и алерты

- Метрики: last_success_age, duration, size, verified status, wal_archive_lag.
- Алерты: backup.failed (critical); last_success > 36 ч (critical); verify fail (critical); wal lag > 15 мин (warning); backups disk < 15% (warning).
- System Overview: статус последнего бэкапа, следующий запуск, результат drill.

## 10. Тесты (этапы 20–21)

- Unit: manifest-схема, retention-логика, идемпотентность запуска.
- Integration: полный цикл backup→verify→restore в scratch на тестовом окружении (реальные PG/Redis/FS).
- Chaos: повреждение объекта → file-level restore; удаление WAL-сегмента → alert; переполнение тома backups.
- Drill-автоматизация: ежемесячный сценарий в CI/staging (TESTING.md).
- Критерий приёмки этапа 20: успешный автоматический restore drill + подтверждённые RPO/RTO на тестовых данных.
