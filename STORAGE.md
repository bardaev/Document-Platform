# STORAGE.md — Файловое хранилище

Версия: 1.0 (ЭТАП 0). Принцип Storage-first: полноценная работа с большими файлами; ничего не загружается целиком в RAM; исходники неизменяемы.

---

## 1. Корневой каталог и структура

Корень: `/srv/document-platform/` (bind-mount в контейнеры; владелец — сервисный uid/gid, права 0750 на каталоги).

```
/srv/document-platform/
├── staging/uploads/     # tusd: незавершённые и завершённые до проверки загрузки
├── objects/             # контент-адресуемые объекты: ab/cd/<sha256> (неизменяемые, 0444)
├── quarantine/          # файлы на проверке / заблокированные (карантин)
├── trash/               # удалённые в корзину файлы до purge (retention 30 дней)
├── metadata/            # производные артефакты: previews/, thumbnails/, ocr/ (регенерируемые)
├── work/                # временные каталоги задач: work/<job_id>/ (input links, output, tmp)
├── backups/             # daily/weekly/monthly/, wal/, manifest-ы
└── logs/                # JSON-логи сервисов (ротация), вне контейнеров
```

Решение D-019: `metadata/` — только **регенерируемые** производные артефакты (превью, thumbnails, OCR-кэш). Источник истины метаданных — PostgreSQL; потеря `metadata/` не теряет данные и восстанавливается фоновыми задачами.

Права и монтирование:

| Каталог | api | tusd | workers | Примечание |
|---------|-----|------|---------|------------|
| staging/uploads | rw (D-044: promote потребляет handoff-источник, cleanup удаляет просроченные файлы) | rw | — | tusd data-dir |
| objects | ro | — | ro (вход) + rw только через Storage Manager promote | файлы 0444, каталоги 0555 после seal |
| quarantine | rw | — | rw (scan) | изолирован от objects |
| trash | rw | — | — | retention purge |
| metadata | rw | — | rw (генерация) | регенерируемо |
| work | — | — | rw (свой job dir) | sandbox плагина видит только свой workdir |
| backups | ro | — | rw (backup worker) | wal — пишет postgres |
| logs | rw | rw | rw | ротация logrotate/встроенная |

## 2. Модель объектов

- **Content-addressed**: объект = байты с именем SHA256. Путь: `objects/<sha[0:2]>/<sha[2:4]>/<sha256>` (2 уровня шардирования, ~65k каталогов максимум на уровень).
- **Дедупликация**: при promote вычисляется потоковый SHA256; если объект существует — переиспользуется, `ref_count++` (транзакционно). Запись `files` создаётся независимо (разные имена/владельцы — один объект).
- **Неизменяемость**: объект никогда не перезаписывается. Результаты конвертации — новые объекты. Повторная запись того же SHA256 — no-op (идемпотентно).
- **ref_count**: увеличивается при создании файла-ссылки, уменьшается при purge. GC удаляет объект при `ref_count=0` и возрасте > grace 7 дней (защита от гонок с незавершёнными транзакциями).
- **Проверка целостности**: периодический integrity_audit сверяет SHA256 на диске с БД (sampling + полный sweep по расписанию), `objects.verified_at`.

## 3. Загрузка: tus protocol

tusd 2.5 (протокол tus 1.0.0, пиннингованный digest) — sidecar за Caddy (`/files/tus/`, `handle` без strip). Фактические расширения tusd: `creation`, `creation-with-upload`, `termination`, `concatenation`, `creation-defer-length`. **Расширение `expiration` tusd не поддерживает** (D-044): TTL сессии 24 ч обеспечивает API (`upload_sessions.expires_at` + cleanup). Max size: 5 GiB (`DP_UPLOAD_MAX_SIZE`, конфигурируемо; контролируется и tusd `-max-size`, и admission).

Поток (детали API — API_SPECIFICATION.md §4.5; все hooks — один внутренний endpoint `POST /internal/tus`, X-Internal-Token + сетевая изоляция):

1. **pre-create hook → API** (синхронный): аутентификация (Bearer JWT HS256 / ApiKey `files:write`, этап 4 minimal — D-044), Admission (size cap, квота `quota.user_bytes`, disk free, доступность clamd в on/required, права на folder), создание `upload_sessions` со статусом active. Hook возвращает tusd **UUID как upload id** (`ChangeFileInfo.ID`) и нормализованные metadata; `upload_sessions.id` = tus upload id. Отказ (`RejectUpload` + HTTPResponse) → 4xx клиенту до приёма байтов.
2. **PATCH чанками**: клиент шлёт чанки (рекомендация UI: 8–32 MiB), tusd пишет в `staging/uploads/<id>` (+ `<id>.info`); докачка после обрыва через HEAD + offset. **post-receive hook** обновляет offset монотонно, только для active-сессий; частота ограничена tusd `-progress-hooks-interval` (5 s). Память tusd ограничена контейнерным лимитом 512 MiB.
3. **pre-finish hook → API** (синхронный, критический; ошибка hook → ошибка клиенту, ложного успеха нет): сверка фактического размера с declared; квота по фактическому размеру (429, включая deferred-length); handoff-hardlink `staging/uploads/<id>.handoff`; `StorageManager.promote(upload_session_id=…)` — потоковый SHA256 (8 MiB), quarantine, `files(status=quarantined)` + outbox `file.scan` в промежуточной транзакции (crash-recovery инвариант), синхронный scan (D-043; relay/worker — этапы 6–7). Оригинал tusd остаётся в staging для HEAD/termination до очистки. **post-finish** (асинхронный в tusd) — идемпотентное подтверждение того же handoff. **Сериализация и восстановление (D-044):** finish одной сессии сериализуется per-upload flock'ом (`metadata/locks/upload-<id>.lock`), удерживаемым через промежуточный commit promote — повторный/конкурентный pre-finish ждёт завершения синхронного сканирования первой операции; идемпотентный успех подтверждается только для терминального состояния файла (ready или финальный вердикт); при промежуточном состоянии (scan pending после сбоя) выполняется `recover_pending_promote` (rescan quarantine при отсутствии отчёта → finalize block или complete_promote), иначе — fail-closed 503 (никогда ложный успех). Порядок блокировок: upload flock → строка сессии → quota advisory → SHA advisory (promote) → строка Object → objects flock.
4. **Сканирование** (FILE_SECURITY.md): clean → objects (`ref_count++`, seal 0444), `files.status=ready`, outbox `file.ready`; infected/suspicious → остаётся в quarantine, `scan_status`, событие, политика block/warn; ошибка/недоступность ClamAV (required) → fail-closed: файл quarantined, конвертация запрещена, retry после восстановления.
5. **post-terminate hook**: active → cancelled + удаление staging-файлов tusd; завершённые опубликованные файлы не затрагиваются; повтор безопасен.
6. **expiration/cleanup**: `cleanup_staging` (CLI `storage-cleanup`) переводит просроченные active-сессии в expired и удаляет их staging-файлы (`.info`/`.handoff` включительно); для finished/cancelled сессий старше TTL удаляются staging-остатки (объекты в objects/ не трогаются); сироты без сессий — по возрасту. **Синхронизация с finish (D-044, `app/storage/upload_lock.py`):** та же per-upload flock-блокировка, что у `UploadService.finish()`, берётся ДО блокировки строки сессии (единый порядок: upload flock → строка upload_sessions → quota advisory → SHA advisory → строка Object → objects flock); после обеих блокировок статус и `expires_at` перепроверяются — состояние до захвата блокировок не используется. Промежуточный commit promote (status=finished при ещё идущем скане) больше не позволяет cleanup удалить `.handoff`/staging во время promote/recovery: cleanup ждёт освобождения flock, видит finished-сессию и удаляет только staging-остатки (объект сохранён). `terminate()`/`post-receive` берут только блокировку строки и flock не требуют — deadlock исключён. Пропущенные из-за занятой строки сессии подхватываются следующим проходом.

Гарантии: байты сначала на диск (tusd), метаданные — после; сироты staging не считаются файлами и чистятся sweep-ом. Повторный pre-finish/post-finish идемпотентен (по upload_session_id: существующий file_id возвращается без повторного promote/ref_count/события).

## 4. Выдача: потоковая, HTTP Range

- `GET /files/{id}/download`: авторизация → `Storage Manager.open_range` → StreamingResponse чанками 8 MiB. Файл целиком в RAM не читается.
- Range: один диапазон `bytes=start-end`; 206 + `Content-Range`; невалидный диапазон → 416; `Accept-Ranges: bytes`; ETag = SHA256; `If-None-Match` → 304; `If-Range` защищает от смены объекта.
- `Content-Disposition: attachment; filename*=UTF-8''<sanitized>`; MIME — определённый по сигнатуре (не по расширению).
- Превью: `metadata/previews/<sha>/page-0001.webp` (MuPDF render → libvips), thumbnails 320px; генерируются maintenance-задачей по `file.ready`; при отсутствии — 404 + UI fallback; регенерация по запросу. Публикация атомарна: полный набор страниц конвертируется во временный каталог и публикуется rename'ом целиком с маркером завершённости (`.complete`); сбой любой страницы не публикует ничего, частичный набор никогда не считается готовым (`exists` только при маркере).
- Большие файлы: sendfile-оптимизация где возможно; backpressure через async-стрим; лимит одновременных отдач на пользователя (admission) для защиты диска/сети.

Примечание Stage 5.4 (D-048, план; спецификация — `docs/architecture/STAGE_5_4_FILE_MANAGER_ARCHITECTURE.md`): preview/thumbnail кэшируются версионированно (`metadata/previews|thumbnails/<sha>/v<gen>/` + manifest, `PREVIEW_GENERATOR_VERSION`), генерируются лениво по запросу (Worker не обязателен), доступ только для `ready` с теми же правами; raw HTML/SVG/PDF не отдаются. Финальное удаление папок — логическое (`folders.deleted_at`), `trash_batch_id` группирует каскад; файлы purge сохраняют историю, `object_id=NULL` и decref ровно один раз; физическая очистка — GC/будущая retention. Межпроцессные блокировки Stage 5.4 — PostgreSQL advisory locks (xact folder-tree; session upload/scan/preview на dedicated connection), без новых filesystem flock; upload/cleanup используют PG session advisory вместо `metadata/locks/upload-*.lock`. Внимание: фактический `deploy/compose/compose.yml` монтирует api `objects/quarantine/trash/metadata:ro` (расходится с таблицей §1 и блокирует promote/preview/rescan в default profile) — требуется отдельное согласованное изменение deployment. Открытые вопросы Stage 5.4 (D-049, proposed/open): безопасное удаление/отбрасывание `quarantined`/`staged` файлов (варианты owner discard / расширение DELETE / admin-операция; quarantined/staged сейчас блокируют folder trash/purge); infected rescan clean не переводит в ready до решения владельца.

## 5. Work-каталоги задач

- `work/<job_id>/` создаётся Storage Manager при старте задачи: `input/` (hardlink или read-only bind на объекты; для форматов, требующих запись рядом — копия), `output/`, `tmp/`.
- Sandbox плагина видит **только** свой workdir (fs-jail), без сети, с rlimits (RESOURCE_MANAGEMENT.md §6).
- Результаты: Worker → `Storage Manager.promote(work/<job_id>/output/*)` → новые объекты + `files(source=conversion, origin_job_id)` + `job_outputs` (одна транзакция с финальным статусом).
- Cleanup: workdir удаляется после завершения задачи (успех/ошибка/отмена); осиротевшие (>24 ч, задача терминальна) — sweep. Входные объекты не трогаются никогда.

## 6. Корзина и retention

- `trash`: файл получает `status=trashed, trashed_at`; байты остаются в objects (объект может быть общим — дедуп!). Физически в `trash/` перемещаются только уникальные не-дедуплицированные артефакты при необходимости; основная модель — логическая корзина в БД + retention.
- Retention 30 дней (settings): purge → `ref_count--`, `files.status=deleted`; GC удаляет объекты с `ref_count=0` после grace 7 дней.
- Восстановление из корзины: `status=ready`, объект жив (если ещё не GC — иначе 410 gone).
- Quarantine retention: infected/suspicious хранятся 30 дней для разбора, затем purge по политике (аудит + событие); clean-файлы не задерживаются.
- Любое удаление пользовательских данных — только явное действие или согласованная retention-политика, с аудитом (AGENTS.md).

## 7. GC и очистка временных данных

GC (maintenance-задача, ежедневно + по запросу):

1. **Mark**: собрать все `files.object_id` со статусами != deleted, активные `job_inputs/outputs`, quarantine-ссылки.
2. **Sweep**: объекты с `ref_count=0` и `created_at < now()-7d`. **Единый протокол синхронизации GC / promote / orphan-cleanup одного SHA** (`app/storage/locking.py`): per-SHA transaction-scoped advisory-блокировки PostgreSQL `pg_advisory_xact_lock(hashtext(sha256))` — работают и когда строки Object ещё нет, освобождаются при commit/rollback/обрыве соединения (crash-safe). Глобальный порядок блокировок (одинаков на всех путях, без инверсий): **(1) advisory per-SHA → (2) строка Object (FOR UPDATE / lock-or-insert upsert) → (3) flock ObjectStore** (краткие FS-секции; flock никогда не удерживается при захвате advisory). GC обрабатывает **по одному кандидату за транзакцию** (commit освобождает все блокировки транзакции — массовая предвыборка недопустима): peek кандидата → `pg_try_advisory_xact_lock` (занятый SHA пропускается) → свежий `FOR UPDATE SKIP LOCKED` с `populate_existing=True` (повторный SELECT обязан обновить ORM-экземпляр из БД: peek уже загрузил строку в identity map сессии, без принудительного обновления проверки видели бы устаревшие ref_count/created_at) → перепроверка пригодности (ref_count/live-ссылки/возраст) под обеими блокировками → **удаление файла под блокировками ДО коммита** → удаление строки + outbox/аудит + коммит. Promote того же SHA берёт ту же advisory-блокировку первой в `_attach_object`, затем lock-or-insert upsert и под блокировками перепроверяет наличие файла с re-seal из собственного источника. Разные SHA параллельны (try-advisory + SKIP LOCKED); коллизии hashtext дают лишь редкую лишнюю сериализацию, не корректность. Crash между unlink и коммитом → откат (блокировки освобождаются): строка остаётся с ref_count=0 (ready-ссылок нет), отсутствующий файл фиксирует integrity sweep, новый promote re-sealит объект; crash после коммита → нет ни строки, ни файла, promote создаёт объект заново. Ни одно чередование не оставляет ready-файл без физического объекта.
3. **Staging**: upload_sessions expired → удалить файлы staging.
4. **Work**: осиротевшие workdir терминальных задач > 24 ч.
5. **Metadata**: превью/OCR-кэш для удалённых объектов; общий лимит размера metadata/ (LRU-очистка при превышении, регенерируемо).
6. Отчёт GC: удалено объектов/байт, ошибки → событие `system.maintenance` + аудит.

Периодическая сверка FS ↔ БД (integrity_audit): файлы без строк, строки без файлов, mismatch SHA256, ref_count drift → отчёт + авто-исправление только для безопасных случаев (сироты staging/work), расхождения пользовательских данных — alert админу, без автоудаления. `sample` ограничивает **только** проход проверки целостности; определение сирот всегда использует полный набор SHA из БД (объект вне выборки — не сирота). Очистка сирот синхронизирована с promote тем же per-SHA advisory-протоколом: блокировка берётся **до** повторной проверки отсутствия строки и удерживается через физическое удаление до коммита — весь интервал «проверка → удаление» защищён, в том числе когда строки ещё нет; promote, ожидающий блокировку, после её освобождения re-sealит удалённый файл под своей блокировкой. Свежие сироты (mtime моложе grace) и DB-backed объекты не удаляются.

Размещение/дедуп (`seal_from`): источник потоково перепроверяется (SHA256 + размер, чанки 8 MiB) перед размещением; существующий объект принимается как цель дедупликации только после проверки его фактического содержимого (SHA256 + размер). Повреждённый объект или несовпадающий источник → `ObjectCorrupted`, ничего не размещается и не перезаписывается; `complete_promote` не переводит файл в ready при несовпадении содержимого quarantine или существующего объекта с записью в БД.

## 8. Ёмкость и файловая система

- Рекомендация: ext4 или XFS на отдельном томе/каталоге; reflink (XFS/btrfs) полезен для копий в work, но не обязателен.
- Одна ФС для staging/quarantine/objects/trash/work — чтобы rename был атомарным и без копий между томами. Если тома разные — promote делает copy+verify+rename (медленнее, документировано).
- Disk admission: свободно ≥ max(20 GiB, 10% тома) для приёма загрузок/задач; < 5% — emergency: пауза dispatch, alert, запрет новых загрузок (RESOURCE_MANAGEMENT.md §9).
- Оценка места: объекты дедуплицированы; work требует до 2× размера входа на задачу; бэкапы — отдельный том/квота рекомендованы.
- Квота пользователя: эффективная = индивидуальное переопределение `user_quotas.user_bytes` (этап 5.3, D-047), иначе системная settings `quota.user_bytes` (по умолчанию безлимит для Personal Server, но поле и проверка есть). Учёт: файлы пользователя (status != deleted) + **зарезервированный `declared_size` активных upload-сессий**; admission и финальная проверка выполняются под per-user advisory-блокировкой (`pg_advisory_xact_lock(hashtext('upload-quota:<user_id>'))`) — одновременные pre-create/finish не могут превысить квоту. creation-defer-length: резерв неизвестен → квота проверяется на фактический размер в `pre-finish` (fail-closed, ничего не публикуется сверх квоты).

## 9. Восстановление хранилища

- Потеря `metadata/` — регенерация (превью/OCR) фоновыми задачами.
- Потеря `work/`, `staging/` — безопасно: задачи перезапускаются (leases), загрузки докачиваются/истекают.
- Повреждение объекта (SHA256 mismatch) — alert, файл помечается `scan_status=error`, восстановление из бэкапа (BACKUP_RESTORE.md §6.2 file-level restore, включая offsite).
- Потеря `objects/` — полное восстановление из бэкапа + WAL для БД; порядок и проверка — RECOVERY.md §8.
- Бэкап objects: rsync/hardlink snapshot (объекты неизменяемы ⇒ инкрементальный бэкап безопасен без блокировок).

## 10. Инварианты (чеклист реализации)

1. Никаких файлов в PostgreSQL; в БД только метаданные/ссылки.
2. Никакого чтения большого файла целиком в RAM (стримы 8 MiB; лимиты sandbox).
3. Исходный объект неизменяем; результат — новый объект.
4. SHA256 вычисляется потоково и проверяется при promote и при integrity sweep.
5. Метаданные меняются только транзакционно с событиями (outbox).
6. Удаление — только явное/retention, с аудитом; GC не трогает объекты с ref_count>0.
7. Sandbox плагина не имеет доступа к objects/quarantine/backups — только свой workdir.

## 11. Статус реализации (этап 3, 2026-12-23)

Реализовано в `backend/app/storage/` (публичный интерфейс — `service.py`, `StorageManager`):

- Объекты: контент-адресуемость SHA256 (потоково, чанки 8 MiB), дедуп, транзакционный `ref_count`, seal 0444/0555; неизменяемость результатов. Seal/дедуп проверяют фактическое содержимое (SHA256+размер) источника и существующего объекта (§7); повреждённый объект не принимается как результат дедупликации.
- Promote staging→quarantine→objects с crash-safety (hardlink+rename, источник живёт до коммита; восстановление `complete_promote` с проверкой содержимого quarantine); идемпотентность по upload_session; сверка declared/actual size (допуск 1%). Гонки GC/promote и orphan-cleanup одного SHA закрыты единым протоколом блокировок (`app/storage/locking.py`, §7).
- Структурный scan (`scan/`: сигнатуры, PDF/ZIP/XML/OLE/image-проверки, zip-бомбы, активный контент) + ClamAV INSTREAM-клиент с режимами off/on/required (fail-closed; контейнер clamd — этап 20f, FILE_SECURITY §6).
- Workdir задач, trash/restore/purge + retention, GC mark-and-sweep (grace из settings), integrity sweep FS↔БД, очистка сирот staging/work, превью/thumbnails (MuPDF→libvips) в `metadata/`.
- Все мутации — транзакционно с outbox-событиями (`events/outbox.py`, D-002; relay — этап 7) и аудитом (`audit/recorder.py`); runtime-настройки читаются из PG (`core/settings_repo.py`).

Операционные команды (до появления планировщика maintenance-задач, этап 6+): `python -m app.cli storage-gc | storage-integrity [--sample N] [--fix-safe-orphans] | storage-cleanup | storage-preview --sha … --format … [--thumbnail]`. Сервисные операции выполняются в API-процессе/CLI синхронно; образ API содержит запинненные qpdf/mupdf-tools/libvips-tools (D-043).

Покрытие storage — 90% (gate ≥85%, host unit + реальный PG17 combine); тесты: `make test`, `make test-db`, `make test-fs`, `make test-storage-large` (1 GiB, плоский RSS), `make coverage-gate`.
