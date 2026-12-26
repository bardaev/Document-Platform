# Stage 5.4 — File Manager: архитектурная спецификация

**Статус:** проект документации этапа 5.4.0, ожидает утверждения владельца и независимого аудита.
**Базовая точка:** `main` = `82155e0` (merge PR #7, Stage 5.3 Users Admin).
**Дата:** 2026-12-26.
**Границы:** только backend API; Web UI File Manager — этап 18; реализация не начата.

---

## 1. Назначение и границы Stage 5.4

Stage 5.4 реализует REST API управления файлами и папками (`API_SPECIFICATION.md` §4.3/§4.4) поверх существующих механизмов: Storage Manager, upload/tus pipeline, centralized authorization (`Principal`, `AccessPolicy`, `FilesReadPrincipal`, `FilesWritePrincipal`, `AdminPrincipal`), Audit Log (`audit/recorder.py`), Outbox (`events/outbox.py`), PostgreSQL, Redis (web-ticket/лимитер).

**Входит в Stage 5.4:**
- Files API: список/поиск/фильтры/сортировка/пагинация, метаданные, download с Range/ETag/If-*, preview, thumbnail, PATCH (rename/move), trash/restore/purge, admin rescan.
- Folders API: поуровневый список/поиск/сортировка/пагинация, создание, карточка со счётчиками, rename/move с защитой от циклов, каскадные trash/restore, логический purge.
- Одна согласованная миграция БД `0004` (новая таблица и nullable-поля/индексы/trigger/backfill), только после утверждения владельцем.
- Backend-тесты: unit, PG17 integration, IDOR/authz, файловая система, Range/большие файлы, конкурентные сценарии, миграции.
- Документация: данный документ, точечные уточнения существующих Markdown-документов.

**Не входит в Stage 5.4:**
- Frontend File Manager/любые UI-изменения (этап 18).
- Jobs/Celery/Workers, конвертация, плагины, sandbox (этапы 6, 9+).
- Outbox relay/WS/SSE/notifications (этапы 7–8) — в 5.4 только запись outbox-строк в транзакции.
- Audit Manager API/UI, Admin API, settings/backups/maintenance (5.5+/этап 20).
- Rate limiting остальных endpoint’ов; в 5.4 только download concurrency limiter (SECURITY.md §9).
- Физическая очистка исторических записей (файлов/папок/tombstones/trash_batches) — будущая retention/backup задача.
- `POST /files/{id}/release` (упоминается в FILE_SECURITY.md §7, но отсутствует в API §4.3) — не вводится без отдельного согласования контракта.
- Production-миграции и production-изменения конфигурации.

---

## 2. Состояние существующей архитектуры (фактический `main`)

### 2.1. Модели и БД
- `Folder`: `backend/app/files/models.py:38-69` — `id, owner_id, parent_id, name, created_at, updated_at, trashed_at`; unique `(owner_id,parent_id,name)` c `NULLS NOT DISTINCT` включает trashed; CHECK `length(name) BETWEEN 1 AND 255`.
- `File`: `files/models.py:72-127` — `id, owner_id, folder_id (FK folders RESTRICT), object_id (FK objects RESTRICT, nullable), name, size, sha256, mime_type, declared_ext, status (file_status), scan_status (scan_status), scan_report jsonb, source, origin_job_id, created_at, updated_at, trashed_at, deleted_at`; partial unique `ux_files_ready_name (owner_id, folder_id, name) WHERE status='ready' NULLS NOT DISTINCT` (`:82-90`); indexes `ix_files_owner_status`, `ix_files_folder`, `ix_files_sha`, `ix_files_trashed` (`:76-79`).
- `UploadSession`: `files/models.py:130-170` — `id, user_id, file_name, declared_size, offset, status (active|finished|cancelled|expired), folder_id FK folders, sha256, file_id FK files, created_at, expires_at, finished_at`.
- Миграции: `0001_initial_schema.py` (folders `:332-365`, files `:595-690`, upload_sessions и др.), `0002_upload_session_status_check.py`, `0003_user_quotas.py`. Триггера циклов в миграциях нет, хотя `DATABASE.md §3.4` заявляет «проверкой в сервисе + триггером».
- Enum: `file_status = staged|quarantined|ready|trashed|deleted`; `scan_status = pending|scanning|clean|infected|suspicious|skipped|error` (`files/models.py:25-35`).

### 2.2. Storage Manager и scan
- `promote` (`storage/service.py:116-217`): sanitize, hash, quarantine hardlink, create `File(quarantined/pending)`, upload_session → finished/file_id, outbox `file.scan`, **commit #1** (`:189`); sync `_scan` (`:193`); blocked → `_finalize_blocked` (`:259-291`, внутренний `session.commit()` `:283`); clean → `store.seal_from` (`:205`), `_attach_object` (`:340-389`: `lock_sha` `locking.py:24`, lock-or-insert Object, `refs.incref`, file object_id/status ready, outbox `file.ready`), **commit #2** (`:207`), unlink source/quarantine.
- `complete_promote` (`:219-257`), `recover_pending_promote` (`:293-324`).
- `rescan` (`:326-339`): читает только `quarantine/<sha>` (`:331-333`), вызывает `_scan`, обновляет `scan_report/scan_status`, commit; **не проверяет status/locks, не вызывает attach/complete_promote, не эмитит события/аудит, не работает для ready**.
- `scan_file` (`storage/scan/structural.py:74`), `ScanReport.ready_allowed` (`:70` = clean|skipped), ClamAV (`:183`).
- `trash.py`: `_get_file` без lock (`:26-30`); `trash_file` (`:33-57`) только ready→trashed, outbox `file.trashed`, audit `file.trash`; `restore_file` (`:60-88`) только trashed→ready, проверка `store.exists`, outbox `file.restored`, audit `file.restore` (**текущий код; целевое поведение Stage 5.4 — release-гейт §6.2: при `release_blocked` 409 `release_blocked` без изменений**); `purge_file` (`:91-121`) только trashed→deleted, `refs.decref`, `object_id=NULL`, outbox `file.purged`, audit `file.purge`; `purge_expired_trash` (`:124-137`).
- `StorageManager.trash/restore/purge/purge_expired_trash` (`storage/service.py:446-466`) открывают собственные сессии и коммитят.
- `refs.py`: `lock_object FOR UPDATE` (`:19-25`), `incref/decref` (`:28-39`), `live_reference_count` (`:42-68`).
- `gc.py`: `gc_collect` (`:42`), grace 7 дней (`:46,51`), per-SHA advisory → object row `FOR UPDATE SKIP LOCKED` → проверка `ref_count`/live refs/возраста → unlink под locks до commit; GC удаляет только ref_count=0.
- `locking.py`: one-key advisory `hashtext(sha256)` (`:24-33`), порядок: SHA advisory → objects row → ObjectStore flock (`:9-15`).
- `streaming.py`: `iter_file_chunks` (`:110-131`) один диапазон, 8 MiB чанки; `ObjectStore.open_range` (`objects.py:127`).
- `paths.py`: `sanitize_name` (`:30-43`: NFC, control/`/`/`\` очистка, trim, reserved names, ≤255), `resolve_inside` (`:56-69`: запрет traversal/symlink escape).
- `preview.py`: `PreviewGenerator.generate_preview` (`:46-61`) только `pdf`/raster images, `_IMAGE_FORMATS` (`:24`), `generate_thumbnail` (`:63-117`) PDF/image → `metadata/thumbnails/<sha>/thumb-320.webp`; `_pdf_preview` (`:119-208`) атомарная публикация с `.complete`; image (`:209+`); текстового preview нет; пути `metadata/<kind>/<sha>` (`:43-44`).
- `upload_lock.py:30-38`: filesystem flock `metadata/locks/upload-<id>.lock` — используется `UploadService.finish` (`uploads/service.py:229-235`) и `cleanup_staging` (`cleanup.py:37,65`).
- `ObjectStore._locked` (`objects.py:52-60`): filesystem flock `metadata/locks/objects.lock` для кратких FS-секций.

### 2.3. Upload pipeline и cleanup
- `uploads/service.py`: `pre_create` (`:109-208`) проверяет folder (exists, `trashed_at is None`, owner, `allow_admin=False`, `:122-127`), quota (`:130-160` с `lock_user_quota`/`effective_user_bytes`), создаёт `UploadSession.active`; `finish` (`:229`) берёт upload flock; `_finish_locked` (`:268-329`) — session row FOR UPDATE, фактический размер/declared, quota под unconditional per-user advisory, handoff, `storage.promote` (`:315-321`) **без повторной проверки folder**; `terminate` (`:125+` в snippet — фактические строки ~355+), `post_receive`; `status` (`:387+`) owner/admin `require_owner`.
- `cleanup.py:29-128`: `cleanup_staging` — expired active → expired; stale finished/cancelled с `expires_at < now` → удаление staging; берёт upload flock → session row FOR UPDATE; recheck expires_at/status.
- `upload_sessions.folder_id` не меняется после pre-create; FK `folders.id` без ondelete (NO ACTION).

### 2.4. Authorization, audit, outbox, deployment
- `auth/authorization.py`: `FILES_READ` (`:58`), `FILES_WRITE` (`:59`), `ADMIN_ONLY` (`:60`); `enforce_access` (`:63`), `require_owner` (`:84`), аннотации `FilesReadPrincipal`/`FilesWritePrincipal`/`AdminPrincipal` (`:231-233`).
- `audit/recorder.py:17-44`: append-only insert в переданную сессию (request_id/ip/user_agent).
- `events/outbox.py:18-37`: insert `events` в переданную сессию; relay отсутствует (этап 7).
- `deploy/compose/compose.yml:65`: API — один контейнер, `uvicorn app.main:app` без `--workers`; `backend/Dockerfile:40` то же; dev `--reload` (`compose.dev.yml:5`).
- **Противоречие deployment:** `compose.yml:108-112` монтирует API `objects`, `quarantine`, `trash`, `metadata` как `:ro` (rw только logs/staging/uploads), тогда как `STORAGE.md §1` указывает quarantine/trash/metadata `rw`, а код `promote`/preview/`upload_lock`/`ObjectStore._locked` требуют записи в objects/quarantine/metadata. Test/dev/tus профили — rw (`compose.test.yml:39-43`). В default deployment upload promote/preview/rescan уже сейчас не смогут писать; требуется отдельное согласованное изменение deployment (или Worker этапа 6+) — см. §22.
- `main.py:88-111`: Redis-клиент создаётся только в lifespan для `WsTicketStore` (локальная переменная; `app.state.ws_ticket_store`), общий `redis_client` в state не публикуется; `DP_REDIS_*` в config (`config.py:87-90`), `redis_timeout_s=2.0`; Redis есть в compose. `db_pool_size=5`, `db_max_overflow=5` (`config.py:50-52`).
- Frontend: `frontend/src/app/routes.tsx:6-9` только `/`/`*`; `package.json:15-25` без TanStack Query/forms/openapi/tus — этап 18.

---

## 3. Утверждённые архитектурные решения

1. **Границы:** Stage 5.4 backend-only; Web UI — этап 18; последовательные подэтапы с приёмкой.
2. **Удаление/корзина:** окончательное удаление папок — логическое; исторические записи и связи сохраняются; физическая очистка — будущая задача. Группировка удаления — `trash_batch_id`; каскад папки создаёт единый batch; restore возвращает только объекты своего batch; ранее отдельно удалённые объекты не восстанавливаются.
3. **Папки/гонки:** запрет move в себя/потомка; защита циклов учитывает конкурентные перемещения; транзакционные блокировки; DB-level защита рассматривается с учётом MVCC/доказуемости.
4. **Загрузки:** pre-create проверяет папку; finish повторно проверяет; нельзя завершить в удалённую/недоступную папку; удаление папки блокирует новые загрузки; существующие сессии не обходят ограничения; незавершённые ресурсы очищаются по согласованной политике.
5. **Права:** пользователь — свои файлы/папки; admin не получает автоматических прав изменять/удалять чужие данные; административный доступ к чужим объектам требует отдельных полномочий. **Роль `admin` и scope `admin:*` НЕ дают автоматического cross-owner read/download/preview/thumbnail.** Предлагаемое отдельное полномочие `files:read:any` — только предложение (open, D-049; требуется утверждение владельца); до утверждения cross-owner чтение, скачивание, preview/thumbnail и `owner_id` для чужого владельца запрещены. Сохраняется отдельная административная политика `rescan`: `AdminPrincipal`, только `quarantined` (включая infected), с аудитом. Все административные операции аудируются.
6. **Download:** только `ready` **и release_allowed** (`infected_at IS NULL AND scan_history_verified=true`); quarantined/trashed/deleted не выдаются; **legacy `ready` с `release_blocked` (включая `scan_history_verified=false`) → 409 `release_blocked` до открытия объекта/стрима/Range/304/audit/лимитера**; `preview_available=false`; Range/ETag/If-Range/304/416; корректные Content-Disposition/MIME; авторизация и проверка прав на каждом запросе.
7. **Preview:** генерация по запросу, результаты кэшируются; не обходит права/статус; HTML/SVG не выдаются как активное содержимое; CSP + `X-Content-Type-Options: nosniff`.
8. **Rescan:** только admin; не открывает доступ автоматически; до положительного результата недоступен для download; все результаты/операции в аудите.
9. **Имена:** перезапись запрещена; конфликты → HTTP 409; единая политика для create/rename/move/restore.
10. **API:** cursor pagination; поиск по имени файла и папки; сортировка по имени, размеру, дате создания и изменения; фильтры folder/status; отдельный режим корзины; явная семантика `folder_id`, включая корень; max page size; дерево папок загружается по уровням; счётчики активных объектов не смешиваются со счётчиками корзины.
11. **Аудит/события:** используются существующие Audit Log и Outbox, без параллельной инфраструктуры. Согласованный публичный перечень событий — §16 (с отдельным описанием внутренних технических событий сканирования).
12. **Миграции:** разрешены при технической необходимости; корректное применение, проверка данных, тесты, безопасный downgrade где возможно.
13. **Открытые вопросы (proposed/open, D-049; не считать утверждёнными):** (O1) полномочие `files:read:any` и механизм его выдачи; до утверждения cross-owner read запрещён; (O2) безопасное удаление/отбрасывание `quarantined`/`staged` файлов (варианты discard/DELETE/admin — §22.1; блокирует часть 5.4.2/5.4.4/5.4.5); (O3) может ли явный admin rescan ранее `infected` файла с clean-результатом переводить его в `ready` (до решения — нет, остаётся `quarantined`); постоянный блок также для всех legacy (`scan_history_verified=false`): restore 409, download/preview legacy ready 409 `release_blocked`; (O4) альтернативная семантика purge активной папки с только tombstone-потомками (текущее поведение — 409, сознательно); (O5) безопасный возврат доступа к legacy `ready`/`trashed` (proposed/open; штатно — повторная загрузка как новый файл; отдельный workflow не проектируется).

**Допуск к обработке (processing gate, D-048/D-049-O3; Job Manager/Worker — Stage 6+/TASK_QUEUE.md):** конвертация использует **тот же постоянный блок**, что и выдача: `processing_allowed = (file.status = 'ready' AND file.infected_at IS NULL AND file.scan_history_verified = true)`. `status='ready'` сам по себе недостаточно; legacy `ready` с `scan_history_verified=false` не допускается ни в `POST /jobs`, ни в `POST /batches`, ни в `job_inputs`, ни Worker'ом при чтении и promote. Заблокированный файл не читается Worker'ом и не создаёт outputs/файлов результата; проверка выполняется при создании задания (атомарно), Worker'ом перед чтением и перед promote. Детали путей/гонок/ошибок — §23.

---

## 4. Модель данных и предлагаемые изменения схемы

### 4.1. Новые/изменённые объекты (миграция `0004`)

```sql
CREATE TABLE trash_batches (
    id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id   uuid NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    root_type  text NOT NULL CHECK (root_type IN ('file','folder')),
    root_id    uuid NOT NULL,
    actor_id   uuid NULL REFERENCES users(id) ON DELETE RESTRICT,
    created_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ix_trash_batches_owner_created ON trash_batches(owner_id, created_at DESC);
```

- `trash_batches` — обязательная таблица provenance для группировки/аудита `trash_batch_id` (без неё невозможно отличить batch file/folder и сохранить историю операций); `root_id` полиморфный (не FK), проверяется приложением.
- `folders`:
  - `trash_batch_id uuid NULL REFERENCES trash_batches(id) ON DELETE RESTRICT`;
  - `deleted_at timestamptz NULL`;
  - `CHECK (deleted_at IS NULL OR trashed_at IS NOT NULL)`;
  - `CHECK (trashed_at IS NULL OR trash_batch_id IS NOT NULL)`;
  - удалить `uq_folders_owner_parent_name`; создать partial unique:
    ```sql
    CREATE UNIQUE INDEX ux_folders_active_name ON folders (owner_id, parent_id, name)
      NULLS NOT DISTINCT WHERE trashed_at IS NULL AND deleted_at IS NULL;
    ```
    (активные папки не пересекаются именами; trashed/deleted имена не резервируются).
- `files`:
  - `trash_batch_id uuid NULL REFERENCES trash_batches(id) ON DELETE RESTRICT`;
  - `CHECK (status <> 'trashed' OR trash_batch_id IS NOT NULL)`;
  - `CHECK (trash_batch_id IS NULL OR status IN ('trashed','deleted'))`;
  - **`infected_at timestamptz NULL`** — постоянный признак: файл хотя бы один раз получил вердикт `infected`; выставляется один раз в финализации scan/rescan и **никогда не сбрасывается** (ни clean-результатом, ни trash/restore/purge; при purge остаётся в истории); NULL = доказанного infected не было; при `scan_history_verified=false` NULL **не означает** отсутствие прошлого infected (история неизвестна);
  - **`scan_history_verified boolean NOT NULL DEFAULT true`** — для новых файлов после миграции `true` (новая версия явно управляет полем; `DEFAULT true` сам по себе не гарантирует историю — см. §19.3); false означает «история сканирований неполная/непроверяемая» и выставляется backfill'ом **всем legacy-строкам** (`staged/quarantined/ready/trashed/deleted`); постоянный fail-closed блок release до отдельного согласованного механизма; не сбрасывается rescan/restore/trash/purge/cleanup. **`release_allowed = (infected_at IS NULL AND scan_history_verified = true)`; `release_blocked = NOT release_allowed`** — единый гейт для rescan→ready, restore (файл/batch), download/HEAD, preview/thumbnail, `preview_available`. **`processing_allowed = (status = 'ready' AND release_allowed)`** (плюс проверки owner/object/admission; см. §23) — гейт допуска входов в конвертацию для всех путей Job Manager/Worker; `release_allowed` без `status='ready'` недостаточно (quarantined/trashed/deleted не допускаются).
- Индексы:
  ```sql
  CREATE INDEX ix_files_owner_folder_status_created
    ON files(owner_id, folder_id, status, created_at DESC, id DESC);
  CREATE INDEX ix_files_trash_batch ON files(trash_batch_id) WHERE trash_batch_id IS NOT NULL;
  CREATE INDEX ix_folders_trash_batch ON folders(trash_batch_id) WHERE trash_batch_id IS NOT NULL;
  CREATE INDEX ix_folders_owner_trashed
    ON folders(owner_id, trashed_at) WHERE trashed_at IS NOT NULL AND deleted_at IS NULL;
  CREATE INDEX ix_folders_owner_parent_trashed
    ON folders(owner_id, parent_id) WHERE trashed_at IS NOT NULL AND deleted_at IS NULL;
  CREATE INDEX ix_upload_sessions_folder_active
    ON upload_sessions(folder_id) WHERE status = 'active';
  ```
- Trigger защиты циклов `folders_no_cycle` (см. §8) + функция; создаётся в миграции; pre-check существующих циклов перед созданием.
- Grants: `app_rw` SELECT/INSERT/UPDATE/DELETE на `trash_batches`; `app_ro`/`backup` SELECT. Остальные таблицы уже имеют grants.

### 4.2. Backfill legacy trash (вариант B)
До 5.4 provenance отсутствует; исторически невозможно отличить ручной trash от каскадного. Выбран безопасный вариант: **отдельный `trash_batches` на каждый legacy trashed объект**:
- для каждого `files.status='trashed'` → batch `root_type='file'`, `root_id=file.id`, `owner_id=file.owner_id`, `actor_id=NULL`, `created_at=coalesce(trashed_at, now())`; `files.trash_batch_id=batch`;
- для каждой `folders.trashed_at IS NOT NULL` → batch `root_type='folder'`, `root_id=folder.id`, `owner_id=folder.owner_id`, `actor_id=NULL`, `created_at=trashed_at`; `folders.trash_batch_id=batch`;
- `deleted` файлы/папки batch не получают (nullable допустим).
- **UX/API:** legacy trashed folder восстанавливает только саму папку (не потомков); legacy files после 0004 имеют `scan_history_verified=false` → restore (файл или folder batch) → **409 `release_blocked`**, остаются `trashed` (не восстанавливаются и не становятся доступны; повторная загрузка — новый файл); неожиданного восстановления вручную удалённых данных нет. Новые cascade-операции работают по batch и подчиняются тому же release-гейту (batch атомарен).
- **Backfill постоянного признака infected (D-049-O3, legacy):** неизменяемой истории сканирований в существующей БД нет (только текущие `files.scan_status`/`scan_report`; `events`/`audit_log` не гарантируют полноту истории infected; `scan_status='clean'` **не доказывает** отсутствие прошлого infected). Поэтому backfill в migration 0004 для **всех legacy-строк независимо от status**: (a) `infected_at = COALESCE(updated_at, created_at, now())` только для строк с текущим `scan_status='infected'` (точное время инфекции неизвестно — оценка, не доказательство даты); для остальных `infected_at=NULL` (неизвестная история не выдумывается); (b) **`scan_history_verified=false` для ВСЕХ существующих строк** (`staged`, `quarantined`, `ready`, `trashed`, `deleted`) — доказать отсутствие прежнего infected нельзя; (c) новые строки после миграции получают `scan_history_verified=true` только от новой версии при активном новом инварианте после полного fence/rollout (§19.3); сам `DEFAULT true` не является доказательством истории. `scan_history_verified=false` **не превращается в true** никаким rescan/restore/trash/purge/cleanup в Stage 5.4 (только отдельный согласованный механизм/решение владельца).
  **Политика по legacy-состояниям:**

  | Legacy status | Можно ли стать доступным после миграции | Пути в `ready` | Доказательство отсутствия прежнего infected | `scan_history_verified` | Доп. меры / поведение |
  |---|---|---|---|---|---|
  | `staged` | нет (непубличный; download/preview/processing недоступны) | нет автоматического; release-blocked | нет | `false` | не выпускается; disposal — D-049-O2 |
  | `quarantined` | нет (и не processing_allowed) | rescan clean/skipped **не** переводит в ready (blocked); attach запрещён | нет (даже при текущем `scan_status='clean'`) | `false` | остаётся `quarantined`; `infected_at` выставляется, если текущий `scan_status='infected'`; disposal — D-049-O2 |
  | `ready` | **нет для выдачи и обработки**: metadata/list доступны владельцу, но `release_blocked=true`/`processing_allowed=false`; `GET/HEAD download`, `preview`, `thumbnail` → **409 `release_blocked`** (до чтения/стриминга/генерации; `preview_available=false`); `POST /jobs`/`POST /batches`/`job_inputs`/Worker/retry → отказ `release_blocked` (§23) | нет автоматического перехода; rescan только для quarantined; требуется повторная загрузка/импорт как новый файл (новая история) либо отдельный согласованный owner-approved legacy revalidation/release workflow (proposed/open, в 5.4 не реализован) | нет | `false` | fail-closed gate на всех путях выдачи контента; metadata не считается разрешением на скачивание; нельзя снять флаг clean-сканом |
  | `trashed` | нет (в корзине; restore заблокирован) | прямой restore файла/folder batch → **409 `release_blocked`**, файл остаётся `trashed`; никакого ready | нет | `false` | purge (trashed→deleted) разрешён, сохраняет маркеры; restore не сбрасывает маркеры; batch restore атомарно падает |
  | `deleted` | нет (терминальный статус; download/preview/processing недоступны; restore 410 `gone`) | нет | нет | `false` | исторические `infected_at`/`scan_history_verified` сохраняются и никогда не сбрасываются; физического удаления истории в 5.4 нет |

**Следствие для конвертации:** ни один legacy-файл после 0004 не удовлетворяет `processing_allowed` (`scan_history_verified=false` у всех, даже если `status='ready'`). Задания, созданные до миграции и ещё не завершённые, не читают содержимое такого файла и переводятся в `failed` с `error.code='release_blocked'`, `retryable=false` (детали — §23, TASK_QUEUE.md §3.1); ручной retry → 409 `release_blocked`. Clean rescan не снимает блок.

- **Физическая модель:** `files.object_id` после purge = NULL (иначе FK RESTRICT не даст GC удалить object row); `files.sha256`, `name`, `folder_id`, `size`, `mime_type`, `origin_job_id`, `trash_batch_id` сохраняются как история; `refs.decref` выполняется ровно один раз при переходе `trashed→deleted`.

### 4.3. DDL-заметка
Полный DDL-проект и порядок миграции/риски — §19. Миграция 0004 к существующим данным: отдельные batch’и; проверки валидируются после backfill; partial unique создаётся до drop старого constraint; downgrade возможен только после проверки дубликатов trashed-имён (см. §19).

---

## 5. Полная модель состояний File и Folder

### 5.1. File
```
staged ──promote phase A──▶ quarantined/pending
# 1) Первичный upload scan (promote phase B):
quarantined/pending (новый файл: scan_history_verified=true) ──scan clean/skipped──▶ ready (object_id set, ref_count+1; release_allowed)
quarantined/pending ──scan suspicious/infected/error──▶ quarantined/<verdict> (no attach/ref_count)
# 2) Rescan обычного quarantined (admin):
quarantined/{pending|suspicious|error|clean*} (infected_at IS NULL AND scan_history_verified=true) ──rescan clean/skipped──▶ ready (object_id set, ref_count+1)
# 3) Rescan ранее infected / неполная история (admin, D-049-O3):
quarantined (infected_at IS NOT NULL OR scan_history_verified=false) ──rescan clean/skipped──▶ quarantined (scan_status/report обновляются, НО infected_at/scan_history_verified НЕ сбрасываются; NO attach, NO ref_count; download blocked; release требует отдельного решения владельца D-049-O3 и до него запрещён)
quarantined/* ──rescan suspicious──▶ quarantined/suspicious (no attach)
quarantined/* ──rescan infected──▶ quarantined/infected (infected_at := COALESCE(infected_at, now()); never ready; no auto-release)
quarantined/* ──rescan error/tool unavailable──▶ quarantined/error (fail-closed)
ready (release_allowed или release_blocked legacy) ──trash──▶ trashed
trashed (release_allowed) ──restore──▶ ready
trashed (release_blocked: infected_at IS NOT NULL OR scan_history_verified=false) ──restore──▶ 409 release_blocked, остаётся trashed (без изменений)
trashed ──purge──▶ deleted (infected_at/scan_history_verified сохраняются)
deleted: terminal (restore/patch/trash → 410; маркеры сохраняются навсегда)
```
**Disposal gap (D-049-O2, proposed/open):** `staged`/`quarantined` файлы нельзя trash (только `ready`) или purge (только `trashed`); folder trash/purge блокируются при наличии `staged`/`quarantined`; infected после rescan может остаться `quarantined` и блокировать родительскую папку владельца. Безопасные варианты discard — §22.1; до решения владельца реализация disposal и связанные части folder trash/purge (5.4.2/5.4.4/5.4.5) заблокированы. **Это не блокирует 5.4.1:** owner-only read/download собственных файлов может выполняться независимо от O2 после закрытия общих предусловий (принятие Stage 5.4.0; migration 0004 в тестовом контуре; решение по deployment storage mounts/Redis limiter); cross-owner read D-049-O1 в обязательный scope 5.4.1 не входит. Скачивание quarantined запрещено; перевод в `ready` ради обхода проблемы запрещён.
- `staged` — промежуточный/непубличный статус, через API не создаётся/не переводится; `quarantined` — metadata доступна владельцу (admin — только свои без утверждённой `files:read:any`; rescan — отдельная admin-политика); download/preview/thumbnail недоступны (403 `scan_blocked`).
- `trashed` — metadata доступна владельцу (admin — только свои, если не утверждено `files:read:any`); download/preview/thumbnail → 409; restore разрешён только при release_allowed, иначе **409 `release_blocked`** и файл остаётся trashed; purge разрешён (в т.ч. для blocked) с сохранением `infected_at`/`scan_history_verified`; `deleted` — 410 для всех операций кроме идемпотентного `DELETE` (204), маркеры сохраняются.
- **Legacy `ready` (после 0004 `scan_history_verified=false`):** metadata/list доступны владельцу, но `release_blocked=true`: `GET/HEAD download`, `preview`, `thumbnail` → **409 `release_blocked`** до чтения/стриминга/генерации/кэша/304/audit; `preview_available=false`; `infected_at IS NOT NULL` также блокирует выдачу и без legacy-флага. Trash такого файла разрешён (он и так не выдаётся), purge сохраняет маркеры; restore обратно в ready заблокирован.
- `staged`/`quarantined` не имеют API-перехода в `trashed`/`deleted` в текущей согласованной модели; это открытый блокирующий вопрос D-049-O2 (§22.1), не решённый в пользу какого-либо варианта.
- **Rescan (сводно, соответствует D-049-O3):** admin rescan разрешён только для `quarantined`; **постоянный блок release:** если `infected_at IS NOT NULL` (файл хотя бы раз получил infected) ИЛИ `scan_history_verified=false` (неполная legacy-история), файл **никогда** не переходит в `ready` автоматически при последующих rescan — clean-результат может обновлять текущие `scan_status`/`scan_report`, но `infected_at` и `scan_history_verified` не сбрасываются (повторные clean-rescan не снимают запрет). Для clean/skipped:
  - `infected_at IS NULL AND scan_history_verified=true` (никогда не был infected; история подтверждена) → `ready` (ровно один attach, `ref_count+1`);
  - `infected_at IS NOT NULL OR scan_history_verified=false` → остаётся `quarantined` (`scan_status='clean'` в report), attach/`ref_count` не выполняются; download blocked; release требует отдельного решения владельца (D-049-O3) и до него запрещён;
  - suspicious/infected/error/tool unavailable → остаётся `quarantined` с обновлённым verdict, без attach/ref_count; infected никогда не ready; автоматический release отсутствует;
  - `ready`/`trashed` → 409 `conflict`; `deleted` → 410 `gone`.
- `file.object_id` non-NULL только у `ready/trashed` (и исторический `deleted` = NULL); `ref_count` инкрементируется один раз при `quarantined→ready`, декрементируется один раз при `trashed→deleted`.

### 5.2. Folder
- **active:** `trashed_at IS NULL AND deleted_at IS NULL`
- **trashed:** `trashed_at IS NOT NULL AND deleted_at IS NULL`
- **deleted (tombstone):** `deleted_at IS NOT NULL` (обязательно `trashed_at IS NOT NULL`)
```
active ──trash──▶ trashed ──restore──▶ active
active(empty) ──DELETE(purge)──▶ deleted
trashed ──DELETE(purge)──▶ deleted
deleted: terminal (restore/patch/trash/folder list → 410; DELETE idempotent 204)
```
- `deleted_at` — только логический tombstone; строки `folders` и `files` не удаляются физически; FK `files.folder_id`/`folders.parent_id` RESTRICT сохраняются.

---

## 6. Семантика корзины, restore и purge

### 6.1. Trash
- **File:** только `ready` → `trashed`, `trashed_at=now`, `trash_batch_id` нового batch (`root_type='file'`); `object_id/ref_count` не меняются; уже trashed — 200 idempotent (новый batch/audit/event не создаётся); quarantined/staged → 409; deleted → 410.
- **Folder:** active → cascade под `folder-tree` lock + row locks:
  1. Если в поддереве есть файлы `staged/quarantined` → 409 `conflict` (processing in progress), rollback без изменений.
  2. Иначе все `active` upload_sessions в поддереве → `cancelled` (audit `upload.cancelled`/payload reason `folder_trashed`, `folder_id`, `trash_batch_id`) — существующие сессии не могут завершиться; их staging удаляется существующим `cleanup_staging` по политике expiry (24h; те же locks).
  3. Создаётся один batch `root_type='folder'`; рекурсивно по **активным** узлам: active папки → `trashed_at=now`, `trash_batch_id=batch`; `ready` файлы → `status='trashed'`, `trashed_at=now`, `trash_batch_id=batch`. Ранее trashed/deleted узлы и их поддеревья пропускаются (сохраняют свой batch/статус).
  4. Уже trashed корневая папка → 200 idempotent, без batch/audit/event.
- **Политика незавершённых ресурсов:** `active` сессии отменяются при trash папки; finish/pre-finish после отмены получает 409 (session not active / folder unavailable); staging-файлы удаляются cleanup после `expires_at` (24h) или terminate hook; tusd-клиент получает ошибку; новые pre-create в trashed/deleted/чужую папку → 404. Активные загрузки, прерванные cancel, не публикуются.

### 6.2. Restore
**Единый release-гейт (D-049-O3) на всех путях restore:** `release_blocked = (infected_at IS NOT NULL) OR (scan_history_verified = false)`; файл может перейти `trashed → ready` только если `release_blocked=false`. Проверка выполняется под `F` lock + `File FOR UPDATE` в той же транзакции, что и переход; `infected_at`/`scan_history_verified` не сбрасываются.
- **File:** только `trashed`; parent folder (если есть) должен быть active:
  - parent trashed → 409 `conflict` (`details.reason="parent_trashed"`);
  - parent deleted → 410 `gone`;
  - file.deleted → 410; file.ready → 200 idempotent (no-op; если ready заблокирован, доступ всё равно 409 `release_blocked` на download/preview, restore его не «лечит»).
  - **release_blocked** → **409 `release_blocked`** (`details: {"reason": "ever_infected"|"legacy_unverified"}`; приоритет `ever_infected`, если `infected_at IS NOT NULL`, иначе `legacy_unverified`), файл **остаётся `trashed`**, никакие поля/батч/audit/outbox не меняются, объект/ref_count не трогаются.
  - Проверки: `object_id` не NULL, `store.exists`; имя не конфликтует с ready-файлом в target folder; всё под locks; при ошибке rollback (410 `gone` / 409 `name_conflict` / 409 `release_blocked`). Успех: `status='ready'`, `trashed_at=NULL`, `trash_batch_id=NULL`; ref_count не меняется; `infected_at`/`scan_history_verified` сохраняются (для новых verified clean файлов остаются NULL/true).
- **Folder (batch restore):** только `trashed` root (`deleted_at IS NOT NULL` → 410; active → 200 idempotent no-op, дети не затрагиваются); parent root folder active/root required (иначе 409/410); `trash_batch_id` root должен быть non-NULL (иначе 409 `conflict`). **Точный состав восстанавливаемых объектов (выборка под `F` xact + row locks):**
  - `B = folder.trash_batch_id`; обход поддерева начинается с root и продолжается **только** по папкам `folders.deleted_at IS NULL AND folders.trashed_at IS NOT NULL AND folders.trash_batch_id = B` (restorable folders). В папки с `deleted_at IS NOT NULL` (tombstone), с другим `trash_batch_id`, а также в active-папки обход не заходит; их содержимое не выбирается.
  - **Восстанавливаемые файлы:** `files.status = 'trashed' AND files.deleted_at IS NULL AND files.trash_batch_id = B AND files.folder_id IN (restorable folders)`; дополнительно parent folder должна быть root или restorable folder (после restore станет active). Только они переводятся в `ready`.
  - **Явно исключаются (skip, не ошибка):** `files.status='deleted'` (purged, даже если `trash_batch_id=B` и `trashed_at`/маркеры сохранены); папки/файлы с `deleted_at IS NOT NULL` (tombstone, даже если `trash_batch_id=B`); все потомки tombstone; объекты других batch (ранее удалённые вручную/отдельно, вложенные batch); любые строки вне restorable-поддерева. Purged/tombstone-строки **не** переводятся в active/ready, не очищают `deleted_at`/`trashed_at`/`trash_batch_id`, не получают `ref_count`, не проверяются на `release_blocked`/object/name и **не блокируют** восстановление оставшихся допустимых объектов. Если под tombstone окажется аномальная строка `status='trashed'` с тем же B — она тоже не выбирается (fail-closed, остаётся как есть); инвариант purge-каскада таких строк не оставляет. Маркеры `infected_at`/`scan_history_verified` у исключённых не меняются.
  - **Проверки только по выбранным restorable объектам (детерминированный порядок до любых изменений):** (1) `release_blocked` любого выбранного файла → **409 `release_blocked`** (`details: {"reason":"release_blocked","blocked_files":N}`; исключённые purged/deleted blocked-файлы не считаются); (2) `object_id IS NULL`/`store.exists` false любого выбранного файла → 410 `gone`; (3) конфликт имени любого выбранного файла/папки с активными папками/ready-файлами или между выбранными (имена deleted/tombstone не резервируются и не конфликтуют) → **409 `name_conflict`**; **любая ошибка → rollback всей транзакции: ни один выбранный объект не восстановлен, `trashed_at`/`trash_batch_id`/статусы/deleted_at не изменены, частично снятых ограничений нет**.
  - **Изменения только для выбранных:** restorable folders → `trashed_at=NULL`, `trash_batch_id=NULL` (`deleted_at` остаётся NULL); restorable files → `status='ready'`, `trashed_at=NULL`, `trash_batch_id=NULL` (`deleted_at` остаётся NULL), `object_id`/`ref_count` не меняются; `updated_at=now`; `infected_at`/`scan_history_verified` не меняются. Purged/deleted потомки не обновляются: `deleted_at IS NOT NULL` и `trashed_at IS NOT NULL` сохраняются (CHECK `folders.deleted_at IS NULL OR trashed_at IS NOT NULL` не нарушается; tombstone никогда не получает `trashed_at=NULL` и не становится active).
  - Строки других batch не меняются; их индивидуальный/собственный restore проходит тот же release-гейт и те же фильтры. Root с одними purged-детьми восстанавливает только сам root (skip удалённых); повторный restore уже active root → 200 no-op.
- **Shift/повтор/concurrency:** повторный restore заблокированного файла всегда 409 `release_blocked` без изменений; после успешного restore (только незаблокированный) повторный → 200 no-op; конкурентные restore/rescan/trash сериализуются `F` xact + row locks (folders/files ordered by id); перечитывание `infected_at`/`scan_history_verified` под `File FOR UPDATE` до перехода; никакой путь не сбрасывает маркеры; ошибка/rollback не оставляет частично восстановленных объектов или частично снятых ограничений.
- **Partial restore:** файл/подпапка при trashed/deleted родителе не восстанавливается (409; сначала restore родителя). Восстановление папки восстанавливает только её batch; вложенные ранее-отдельные trashed папки/файлы остаются в корзине и восстанавливаются отдельно при активном родителе.
- **Deleted:** restore → 410 `gone`; `DELETE /files/{id}` для deleted → 204 idempotent; `DELETE /folders/{id}` для deleted → 204 idempotent. Маркеры `infected_at`/`scan_history_verified` для deleted сохраняются навсегда (не сбрасываются).

### 6.3. Purge
- **File `DELETE /files/{id}`:** только `trashed`; под `folder-tree` lock + `File FOR UPDATE`: `refs.decref` (object row lock; `ref_count` не может стать <0), `object_id=NULL`, `status='deleted'`, `deleted_at=now`, `updated_at=now`; `trashed_at` и historical fields (`name/folder_id/sha256/size/mime_type/origin_job_id/trash_batch_id`) сохраняются; **`infected_at` и `scan_history_verified` сохраняются без изменений (purge/cleanup никогда не сбрасывают постоянный блок)**; purge разрешён и для `release_blocked` trashed. Повторный — 204 idempotent без audit/event/ref_count. ready/quarantined/staged → 409.
- **Folder `DELETE /folders/{id}`:** только логическое удаление (tombstone):
  - active: разрешено только если нет строк `files WHERE folder_id=id` (любой status) и `folders WHERE parent_id=id` (любой status); иначе 409 `conflict` (сначала trash/purge содержимое). **Сознательное следствие сохранения FK/истории:** исторические tombstone-строки (`folders.deleted_at IS NOT NULL` или `files.status='deleted'`) тоже блокируют purge активной родительской папки; физическое удаление исторических записей в Stage 5.4 не выполняется. Безопасный обход в рамках текущей модели: сначала `POST /folders/{id}/trash` (tombstone-дети пропускаются), затем `DELETE /folders/{id}` (trashed purge помечает поддерево deleted, сохраняя историю/FK). Альтернативная семантика — только предложение (D-049-O4, §22): разрешить активный tombstone родителя при наличии только trashed/deleted потомков без удаления/изменения потомков; требует утверждения владельца. Создаётся batch (root folder) для tombstone, `trashed_at=now`, `deleted_at=now`, `trash_batch_id=batch`; audit `folder.purge`, event `folder.purged`; 204.
  - trashed: под `folder-tree` lock + row locks поддерева: active upload sessions (не должно быть) → 409; файлы `ready/quarantined/staged` → 409 (rollback); `trashed` файлы → purge (то же, что file purge: decref ровно один раз, object_id=NULL, status deleted, deleted_at now); `deleted` skip; папки поддерева с `deleted_at IS NULL` → `deleted_at=now` (trashed_at/trash_batch_id сохраняются); skip deleted; audit `folder.purge` summary, per-object outbox events; 204.
  - физическое удаление объектов выполняет только GC (`gc.py:42+`) после `ref_count=0` и grace 7 дней; purge никогда не удаляет объект, на который есть другие ссылки (другие файлы/владельцы/job links — `refs.live_reference_count`).
- **История:** строки `files`/`folders`/`trash_batches` сохраняются; `files.object_id=NULL` обязателен для разрыва FK перед GC rows; `sha256` сохраняет identity; **маркеры `infected_at`/`scan_history_verified` не очищаются ни purge, ни cleanup, ни GC**.

---

## 7. Каскадные операции и `trash_batch_id`

- Инварианты batch:
  - batch создаётся только при реальном переходе active→trashed (не при no-op);
  - все объекты каскада имеют один `trash_batch_id`, root batch — корневая папка (`root_type='folder'`, `root_id=folder.id`); при индивидуальном trash — `root_type='file'`, `root_id=file.id`;
  - trashed-объекты, уже имевшие другой batch, не переприсваиваются и не включаются в новый каскад;
  - restore folder выбирает только `trash_batch_id = folder.trash_batch_id` в поддереве;
  - вложенные batch’и: child trashed отдельно → свой batch; parent trash позже пропускает child-поддерево; restore parent оставляет child trashed; restore child возможен после того, как parent active.
- `trash_batches` retention: строки сохраняются вместе с историей; физическая очистка — будущая задача.
- `files` и `folders` FK на batch — `ON DELETE RESTRICT` (batch нельзя удалить, пока есть ссылки; в 5.4 batch не удаляются).

---

## 8. Защита от циклов и конкурентных перемещений

### 8.1. Протокол
1. **Сервис (обязателен для всех API-путей):** каждая транзакция, читающая/меняющая дерево папок, берёт транзакционный PostgreSQL advisory lock **до любого чтения/блокировки folders/files**:
   `SELECT pg_advisory_xact_lock(NS_FOLDER_TREE, hashtext(:owner_id))` (двухключевой `(int4,int4)` namespace, не пересекается с существующими one-key advisory `hashtext(sha)`/`upload-quota`). Исключение по порядку: job-scoped транзакции (Gate 1/2/3, retry) сначала берут `jobs` row `FOR UPDATE` (`J`, ordered `job_id`), затем `F` до любого чтения `folders/files`; `F` никогда не берётся после `S/R/X` (§17).
   В READ COMMITTED последующие statements после ожидания lock’а получают свежий snapshot и видят коммиты победителя.
2. Под этим lock’ом выполняется рекурсивная проверка (CTE) для create/move: parent существует, тот же owner, не self, не потомок; только затем запись. Lock удерживается до commit/rollback.
3. **Длительные операции, проходящие через несколько commit (`promote`),** не удерживают `folder-tree` между фазами: phase A (создание quarantined File) и phase B (перевод в ready) — отдельные транзакции, каждая берёт `F` xact lock; между ними папка не может быть trashed/purged, т.к. folder trash/purge предусловием отклоняют наличие `quarantined` файла в поддереве, а phase B повторно проверяет folder active под `F`. (Альтернатива — session-level `F` lock на время scan — отклонена: блокирует папку до 120 c; при необходимости protocol допускает её, но выбран phase-split.)
4. **DB trigger `folders_no_cycle` (defense-in-depth, миграция 0004):**
   - `BEFORE INSERT OR UPDATE OF parent_id, owner_id ON folders FOR EACH ROW`;
   - не использует собственный advisory lock и recursive CTE;
   - проверяет `NEW.parent_id <> NEW.id`; владельца parent = `NEW.owner_id`;
   - обходит цепочку предков циклом с **locking read** `SELECT parent_id, owner_id FROM folders WHERE id = cur FOR SHARE`; если `cur = NEW.id` → `RAISE check_violation`; ведёт `seen` массив/ограничение глубины; выходит при `parent_id IS NULL`/отсутствии строки (FK).
   - **MVCC-оговорка:** advisory lock внутри trigger и recursive CTE **не доказывают** защиту: snapshot внешнего statement может быть до коммита победителя. Поэтому trigger не является единственной гарантией; для прямых SQL-мутаций locking-read обход даёт актуальные версии строк, но конкурентные прямые writers могут получить deadlock (SQLSTATE 40P01) — одна транзакция абортится, цикл не коммитится. API-пути сериализованы `F` lock’ом и deadlock не создают. Все внешние writers обязаны следовать протоколу захвата `F` lock; это документируется в DATABASE/STORAGE.

### 8.2. Сравнение подходов
| Подход | Оценка |
|---|---|
| Filesystem flock | отклонён: local FS/хост, metadata `:ro` в default compose (`compose.yml:112`), не межхостовый, bypass |
| PG transaction advisory | **выбран** для single-tx folder/file/tree операций; централизован, auto-release, multi-process/host |
| PG session advisory | **выбран** для multi-tx/долгих операций (upload finish/cleanup, rescan, preview) на dedicated `NullPool` conn |
| Row locks | используются для строк folders/files/sessions/objects; сами по себе не закрывают гонку «дерево целиком» |
| DB trigger | defense-in-depth с locking-read; не единственная гарантия; без advisory/recursive snapshot-зависимости |

---

## 9. Согласованность с upload sessions и tusd

- **pre-create:** под `F` xact lock проверяет folder (`owner_id == principal.user_id`, `trashed_at IS NULL`, `deleted_at IS NULL`), иначе 404; затем quota advisory, создание `upload_session`. Новая загрузка в trashed/deleted/foreign папку невозможна.
- **finish:** (U lock → phase A tx: F → session row `FOR UPDATE` → recheck folder/owner/active → quota → promote phase A/completion; scan вне tx; phase B tx: F → File row → recheck folder active → SHA/object → attach). `finish` при `folder` trashed/deleted/foreign → 409 `conflict` (никакой публикации; сессия/статус не становится ready). При `session.status='cancelled'` (после folder trash) → 409 `conflict` "Upload session is not active". uid/owner/folder_id сессии неизменяемы; finish читает `folder_id/user_id` до locks (plain SELECT), затем перепроверяет под lock’ами.
- **Folder trash:** под `F` lock отменяет active upload_sessions поддерева (`cancelled`) и при наличии `staged/quarantined` файлов отклоняет 409 (rollback). Новые pre-create блокируются после commit (папка trashed). Уже созданные сессии не могут завершиться (cancelled/trashed); staging очищается существующим cleanup по expiry (24h) и terminate-hook; никакие данные не публикуются.
- **Folder move:** разрешён и для папок с active uploads (folder_id не меняется); parent target active same owner; никаких cross-owner перемещений.
- **Cleanup/expire:** использует PG session-level `U(upload_id)` (замена filesystem flock) → session row FOR UPDATE → recheck `expires_at/status`; не берёт `F`; cleanup не удаляет staging для `finished` сессий, пока finish держит `U` (existing behavior сохранён); cancelled-сессии чистятся по `expires_at < now` (24h), ручной terminate очищает сразу.
- **tusd hooks** (`/internal/tus`) остаются с `X-Internal-Token`; pre-create/finish ошибки возвращаются в формате hook (`RejectUpload`+`HTTPResponse`), коды 404/409/429/503 сохраняются; регрессия `tests/db/test_uploads_hooks.py`, `tests/tus/*` обязательна.
- **Квота:** effective quota (`user_quotas`/`quota.user_bytes`) под `lock_user_quota`; purge уменьшает used (status deleted), trash/restore не меняют; folder ops не берут quota lock (purge only decreases used; admission reads are safe/conservative).

---

## 10. Матрица разрешений пользователя и администратора

**Базовый принцип (утверждён):** роль `admin` и scope `admin:*` **НЕ** являются автоматическим разрешением на чтение/скачивание/preview/thumbnail чужих файлов/папок. Cross-owner доступ — отдельное полномочие, которого сейчас нет; предлагаемое имя — `files:read:any` (proposed/open, D-049-O1, требует утверждения владельца). До утверждения такого полномочия:
- admin по умолчанию работает только со своими файлами/папками;
- `owner_id` в `GET /files`/`GET /folders`, отличный от self, → 403 `forbidden` (проверка capability до разрешения owner_id; не раскрывает существование пользователя);
- `GET /files/{id}`, download, preview, thumbnail, `GET /folders/{id}` чужого объекта для admin → 404 `not_found` (как foreign для user);
- role `admin` **не даёт** `files:read:any`; `admin:*` **не даёт** `files:read:any` (не является wildcard для этой capability);
- отдельное исключение — **rescan**: `AdminPrincipal` (role admin или API key с `admin:*` и текущей ролью admin), только `quarantined`, любой owner, обязательный audit;
- никакого cross-owner write (PATCH/trash/restore/purge/создание/перемещение чужих папок) нет и не предлагается.

**Предлагаемое полномочие `files:read:any` (не утверждено, вариант для решения владельца):**
- независимая capability, не выводится из роли `admin` и не даётся scope `admin:*`;
- для API key — явный scope `files:read:any` (предлагается разрешать только admin-role ключам; требует утверждения; в `ALLOWED_SCOPES`/policy добавить после согласования);
- для JWT — отдельный механизм выдачи capability (additive claim/настройка; не входит в D-045; требует отдельного ADR/утверждения). До его появления JWT admin cross-owner read не имеет;
- покрывает `owner_id`, metadata, download, preview, thumbnail чужих объектов; **не покрывает mutations**;
- проверка при отсутствии capability: `owner_id != self` → 403; foreign id → 404.

**Матрица (состояние по умолчанию до утверждения `files:read:any`):**

| Endpoint | owner (user; admin — свои) | admin (чужие) default | Policy / примечание |
|---|---|---|---|
| `GET /files` | да | **нет**; только при утверждённом `files:read:any` | `FilesReadPrincipal`; `owner_id` требует capability; default self |
| `GET /files/{id}` | да (не deleted) | **нет** → 404; capability proposed | `FilesReadPrincipal` |
| `GET`/`HEAD /files/{id}/download` | да (ready) | **нет** → 404; capability proposed | `FilesReadPrincipal`; без `allow_admin=True`; quarantined owner 403 `scan_blocked`; trashed 409; deleted 410 |
| `GET /files/{id}/preview` | да (ready) | **нет** → 404; capability proposed | `FilesReadPrincipal` |
| `GET /files/{id}/thumbnail` | да (ready) | **нет** → 404; capability proposed | `FilesReadPrincipal` |
| `PATCH /files/{id}` | да (ready) | **нет** → 404 | `FilesWritePrincipal`, owner-only |
| `POST /files/{id}/trash` | да (ready) | **нет** → 404 | `FilesWritePrincipal`, owner-only |
| `POST /files/{id}/restore` | да (trashed) | **нет** → 404 | `FilesWritePrincipal`, owner-only |
| `DELETE /files/{id}` | да (trashed) | **нет** → 404 | `FilesWritePrincipal`, owner-only |
| `POST /files/{id}/rescan` | нет | **да** (quarantined, любой owner) | **`AdminPrincipal`** (отдельная политика); audit обязателен; не требует `files:read:any` |
| `GET /folders` | свои | **нет**; только при утверждённом `files:read:any` | `FilesReadPrincipal`; `owner_id` требует capability; default self |
| `GET /folders/{id}` | свои | **нет** → 404; capability proposed | `FilesReadPrincipal` |
| `POST /folders` | свои active parent | **нет** → 404 | `FilesWritePrincipal`, owner-only |
| `PATCH /folders/{id}` | свои active | **нет** → 404 | `FilesWritePrincipal`, owner-only |
| `POST /folders/{id}/trash` | свои | **нет** → 404 | `FilesWritePrincipal`, owner-only |
| `POST /folders/{id}/restore` | свои | **нет** → 404 | `FilesWritePrincipal`, owner-only |
| `DELETE /folders/{id}` | свои | **нет** → 404 | `FilesWritePrincipal`, owner-only |

- API keys: `files:read` — owner read/download/preview/thumbnail; `files:write` — owner mutations; `admin:*` (+ role admin) — rescan (`AdminPrincipal`); `files:read:any` — предлагаемая отдельная cross-owner read capability (не выдаётся автоматически; proposed/open).
- Ошибки порядка проверки: 401 → 403 policy/scope/capability (`owner_id != self` без capability; `status=quarantined` non-admin) → 404 существование/ownership (foreign id) → статусные 403/409/410. Admin mutation foreign — 404. Все административные операции (`rescan`) аудируются (`file.rescan`, actor admin). До утверждения `files:read:any` cross-owner read/download/preview/thumbnail/admin list other owner **не разрешены**; это не «недокументированная» возможность, а явный запрет.
- **AccessPolicy (предложение, требует утверждения):** для files/folders read-политик `FilesReadPrincipal` сохраняет owner scope; cross-owner read реализуется отдельной capability-проверкой `files:read:any` (например, `FilesReadAnyPolicy`/`has_capability`) ДО раскрытия существования объекта; **не** через `allow_admin=True` и **не** через `admin:*`. Для API key capability = явный scope `files:read:any`; для JWT — отдельный additive механизм (TBD, не в D-045). До утверждения capability-проверка всегда false. `require_owner` для files/folders вызывается с `allow_admin=False`; rescan использует отдельный `AdminPrincipal` и ownership не проверяет. В текущем `main` `allow_admin=True` остаётся только у существующего uploads status (этап 4, legacy-исключение, вне 5.4).

---

## 11. Контракт Files API

Общие коды: 400 `validation_error`; 401 `unauthorized`; 403 `forbidden` / `scan_blocked`; 404 `not_found`; 409 `conflict` / `name_conflict`; 410 `gone`; 415 `unsupported_media_type`; 416 `range_not_satisfiable` (additive, details `{"size": int}`); 429 `rate_limited`/`quota_exceeded`; 503 `service_unavailable`; 500 `internal`. Единый envelope (`API_SPECIFICATION.md §2`); `request_id` в теле и `X-Request-Id`.

### 11.1. Схемы
`FileMetadata`:
```json
{
  "id": "0b9c7a52-...", "name": "report.pdf", "size": 734003200,
  "sha256": "9f2c9a...64hex", "mime_type": "application/pdf",
  "status": "ready", "scan_status": "clean",
  "folder_id": "22222222-...|null",
  "created_at": "2026-12-25T10:00:00Z",
  "origin_job_id": null, "preview_available": true
}
```
`FileListResponse`: `{"items":[FileMetadata...],"next_cursor":"opaque-or-null"}`.
`preview_available`: `true` iff `status=="ready" AND infected_at IS NULL AND scan_history_verified=true` (release_allowed) и формат previewable (`pdf`, raster `png/jpeg/gif/tiff/webp/bmp`, `text`); capability, не факт наличия кэша; для `release_blocked` файлов `preview_available=false`.

### 11.2. `GET /api/v1/files`
- **Назначение:** список файлов с фильтрами, поиском, сортировкой, cursor-пагинацией; режим корзины/карантина.
- **Разрешения:** `FilesReadPrincipal`; scope owner=self. `owner_id` для чужого владельца — только при утверждённой capability `files:read:any` (proposed/open, D-049-O1); до утверждения admin/любой principal с `owner_id != self` → 403 `forbidden`. `status=quarantined` — только admin в своём scope (для чужого owner — при capability).
- **Параметры:**
  - `folder_id?`: UUID | literal `root`; **опущено = без фильтра по папке** (все файлы scope/status). `folder_id=root` = `folder_id IS NULL`; UUID = конкретная папка (для ready/quarantined — active folder scope, иначе 404; для trashed — любая не-deleted папка scope). `folder_id=null`/`""` → 400 `validation_error`.
  - `status?`: `ready` (default) | `trashed` | `quarantined` (только admin; non-admin → 403 `forbidden`); `deleted`/`staged`/иное → 400.
  - `q?`: trim 1..255; case-insensitive substring по `name` (экранирование `%`, `_`, `\`).
  - `mime?`: exact `mime_type`, 1..255.
  - `sort?`: `name|size|created_at|updated_at` с optional `-` (default `-created_at`); invalid → 400. Tie-breaker `id` в том же направлении.
  - `cursor?`: opaque base64url JSON `{"v":1,"sort":...,"value":...,"id":...,"scope":hash(owner,folder,status,mime,q)}`; invalid/mismatch → 400.
  - `limit?`: 1..200 default 50; invalid → 400.
  - `owner_id?`: UUID; требует утверждённой capability `files:read:any` (proposed/open); до утверждения `owner_id != self` → 403 `forbidden` для всех; non-admin также 403; unknown owner → 404 (после capability-проверки); опущено = self.
- **Ответ 200:** `FileListResponse`. `deleted`/`staged` не включаются.
- **Ошибки:** 400/401/403/404/500.
- **Конкурентность:** read-only snapshot; без locks; keyset без OFFSET.
- **Аудит/события:** нет.
- **Пример:** `GET /api/v1/files?folder_id=root&status=ready&q=report&sort=-updated_at&limit=50`.

### 11.3. `GET /api/v1/files/{id}`
- **Разрешения:** `FilesReadPrincipal`; owner (включая admin для своих). Admin foreign — только при утверждённой `files:read:any`; по умолчанию foreign → 404.
- **Ответ 200:** `FileMetadata` (включая trashed/quarantined metadata владельца; admin — свои; чужие только с capability).
- **Ошибки:** 404 unknown/foreign; 410 deleted; 401/403.
- **Конкурентность/аудит:** read-only, без audit/events.

### 11.4. `GET`/`HEAD /api/v1/files/{id}/download`
- **Разрешения:** `FilesReadPrincipal`; owner (admin — только свои, если не утверждено отдельное `files:read:any`; `allow_admin=True` не используется). Ownership/foreign → 404 до проверки статуса.
- **Статусы/ошибки:** ready **и release_allowed** (`infected_at IS NULL AND scan_history_verified=true`) → 200/206/304; foreign/unknown → 404; deleted → 410 `gone`; trashed → 409 `conflict`; staged → 409; quarantined → 403 `scan_blocked`; **ready, но `release_blocked=true`** (legacy `scan_history_verified=false` или `infected_at IS NOT NULL`) → **409 `release_blocked`** (`details.reason="ever_infected"|"legacy_unverified"`; иначе общий `conflict`), проверяется **до** открытия объекта/Range/ETag/304/стрима; ready+object missing → 410 `gone`; 401/403 policy. Для legacy `ready` metadata/list остаются доступны владельцу, но контент не выдаётся; `release_blocked` не снимается download/HEAD/Range/условными запросами.
- **Заголовки:** `ETag: "<sha256>"`, `Accept-Ranges: bytes`, `Content-Type: <mime_type>`, `Content-Disposition: attachment; filename="<ascii-fallback>"; filename*=UTF-8''<pct-encoded>`.
- **Range:** один диапазон `bytes=start-end|start-|-suffix`; end clamp к `size-1`; `start>=size`/suffix=0/пустой файл Range → 416 `range_not_satisfiable` + `Content-Range: bytes */<size>`; multi-range (`a-b,c-d`) → 416; malformed/unit ≠ bytes → 416. 206: `Content-Range: bytes start-end/size`, `Content-Length: end-start+1`. Пустой файл без Range → 200 `Content-Length: 0`.
- **Условные:** `If-None-Match` match (или `*`) → 304 без тела (Range игнорируется); nonmatch + Range → 206; `If-Range` strong ETag match → honor Range, иначе игнорировать Range → 200 full; weak/date не поддерживаются.
- **HEAD:** поддерживается (additive, зафиксировать в API_SPEC): те же auth/статусы/заголовки/ETag/Accept-Ranges/Content-Length/If-None-Match→304; тело отсутствует; Range на HEAD игнорируется (200 headers); не занимает stream slot и не пишет download audit. Для `release_blocked` HEAD также → 409 `release_blocked` (no object open/headers/304).
- **Потоковость:** `StorageManager.open_range(sha,start,end+1)`/`iter_file_chunks` (`streaming.py:110-131`), 8 MiB чанки, без чтения целиком в RAM; закрытие файла в generator finally.
- **Конкурентность:** объект immutable; ETag=sha; при обрыве/рестарте объект не меняется; limiter освобождает слот в finally/по lease.
- **Аудит:** `file.download` синхронно на каждый GET-стрим (actor/principal, target file, payload `{file_id,name,range,bytes_expected}`; request_id/ip/user_agent; без содержимого). HEAD/отказы не аудируются.
- **Лимитер:** 4 одновременных стрима/user (SECURITY §9) — Redis Lua sorted-set semaphore (`dl:<user_id>`, member=stream_id, score=expiry; acquire atomic remove expired/count/add; lease 120s + heartbeat per chunk; release finally; key TTL; multi-worker shared; Redis error → fail-open с warning, т.к. SECURITY §9 допускает сброс эфемерных лимитов; 429 `rate_limited` + Retry-After + X-RateLimit-*). Settings: `rate_limit.download_concurrent=4`.

### 11.5. `GET /api/v1/files/{id}/preview`
- **Разрешения:** `FilesReadPrincipal`; owner (admin — только свои без capability `files:read:any`; proposed/open); только `ready` **и release_allowed** (`infected_at IS NULL AND scan_history_verified=true`); остальные статусы/ошибки как download: quarantined owner 403 `scan_blocked`, **ready+release_blocked → 409 `release_blocked`** (до генерации/кэша/304; кэш не создаётся/не отдаётся), trashed 409, deleted 410, object missing 410; foreign → 404.
- **Ответ 200:** PDF → `image/webp` (первый сгенерированный WebP page-0001 из `metadata/previews/<sha>/v<gen>/`); images → `image/webp` (`image.webp`); text (`format_key=='text'` / `text/*`) → `text/plain; charset=utf-8` (читаем ограниченный префикс 256 KiB, errors='replace', без HTML-интерпретации); SVG/HTML/RTF/unknown → 415 `unsupported_media_type` (raw active content запрещён).
- **Заголовки:** `Content-Type`, `Content-Disposition: inline; filename="preview-<id>.webp"`/text, `X-Content-Type-Options: nosniff`, `Content-Security-Policy: sandbox; default-src 'none'`, `Cache-Control: private, max-age=300`, `ETag: "preview-<sha>-p1-v<gen>"`/`"preview-<sha>-text-v<gen>"`, `If-None-Match` → 304.
- **Ошибки:** 401/403/404/409/410/415/503 (mutool/vips unavailable/timeout → 503 `service_unavailable`; unexpected → 500 `internal`).
- **Конкурентность:** PG session advisory `preview:<sha>` на dedicated `NullPool` connection; генерация в threadpool вне DB tx; после генерации короткая tx-проверка file ready+release_allowed/object (если за время генерации файл стал trashed/deleted/blocked — не публиковать/не отдавать, вернуть соответствующий 409/410/403); кэш версионируется (`PREVIEW_GENERATOR_VERSION`, bump при смене tools/params/DPI/max_pages); несовпадение/отсутствие манифеста/директории → regenerate атомарно; старые версии удаляются best-effort после публикации; при busy lock ждать (blocking) или timeout 503 (рекомендуется blocking lease время генерации ≤120с).
- **Аудит/события:** по умолчанию нет (preview read; можно audit при первом generation? решено: audit `file.preview` не вводим, только download audit; если владелец захочет — отдельно).

### 11.6. `GET /api/v1/files/{id}/thumbnail`
- **Разрешения/статусы:** как preview (owner; admin только свои без capability `files:read:any`); только PDF/raster images; ready+release_blocked → 409 `release_blocked` до генерации; text/unsupported → 415.
- **Ответ 200:** `image/webp` 320px из `metadata/thumbnails/<sha>/v<gen>/thumb-320.webp`; заголовки inline/nosniff/CSP/Cache-Control/ETag `"thumb-320-<sha>-v<gen>"`; `If-None-Match`→304.
- **Ошибки/конкурентность:** как preview; lazy generation под PG `preview:<sha>` lock; version cache/invalidation §14.
- **Аудит:** нет.

### 11.7. `PATCH /api/v1/files/{id}`
- **Назначение:** rename/move готового файла.
- **Разрешения:** `FilesWritePrincipal`, owner-only; admin foreign → 404.
- **Request schema (strict, `extra="forbid"`):** `{"name"?: string, "folder_id"?: uuid | null}`; at least one field; `name` → `sanitize_name` (`paths.py:30`), пустое/невалидное → 400 validation_error; `folder_id=null` → root; `folder_id` должен быть active same owner (иначе 404); `folder_id` нельзя null/foreign.
- **Статусы/ошибки:** только `ready` (deleted 410; trashed/quarantined/staged 409 `conflict`); name conflict → 409 `name_conflict` rollback; no-op → 200 без audit/event; invalid body → 400; 401/403/404.
- **Ответ 200:** `FileMetadata`.
- **Конкурентность:** lock order `U(нет) → F xact → R target folder (ordered) → File FOR UPDATE`; unique index защищает race; rollback на конфликте.
- **Аудит/события:** rename → audit `file.rename`, public event `file.updated` payload `{changed_fields:["name"],name}`; move → audit `file.move`, public event `file.moved` payload `{changed_fields:["folder_id"],folder_id}`; оба → оба; без содержимого.

### 11.8. `POST /api/v1/files/{id}/trash`
- **Разрешения:** `FilesWritePrincipal`, owner-only.
- **Поведение:** unknown/foreign 404; deleted 410; trashed → 200 idempotent no-op; quarantined/staged → 409 `conflict`; ready → new batch root file, `status=trashed`, `trashed_at=now`, `trash_batch_id=batch`; object/ref_count без изменений.
- **Ответ 200:** `FileMetadata` (trashed).
- **Конкурентность:** `F xact → File FOR UPDATE`; повтор/гонка сериализуются; idempotent.
- **Аудит/события:** audit `file.trash`; public `file.trashed` payload `{name, trash_batch_id, root_id}`.

### 11.9. `POST /api/v1/files/{id}/restore`
- **Разрешения:** `FilesWritePrincipal`, owner-only.
- **Поведение/ошибки:** unknown/foreign 404; deleted → 410 (маркеры сохраняются); ready → 200 idempotent no-op (не снимает `release_blocked`; выдача всё равно 409 `release_blocked`); trashed: **release_blocked → 409 `release_blocked`** (`details.reason="ever_infected"|"legacy_unverified"`; файл остаётся `trashed`, ничего не меняется; включая legacy с `scan_status='clean'`); parent folder trashed → 409 `conflict` `{reason:"parent_trashed"}`; parent deleted → 410 `gone`; object missing → 410 `gone`; name conflict → 409 `name_conflict`; success (только release_allowed) → ready, clear `trashed_at`/`trash_batch_id`; `infected_at`/`scan_history_verified` не меняются (маркеры никогда не сбрасываются); ref_count не меняется.
- **Ответ 200:** `FileMetadata` (ready).
- **Конкурентность:** `F xact → R parent folder FOR SHARE/UPDATE → File FOR UPDATE`; перечитывание `infected_at`/`scan_history_verified`/`status` под `File FOR UPDATE` (включая результат конкурентного rescan/trash); проверка release-гейта и переход в `ready` в одной tx; все проверки до изменений; rollback all-or-nothing (ошибка не оставляет частичных изменений/снятых ограничений).
- **Аудит/события:** audit `file.restore`; public `file.restored` payload `{trash_batch_id?}`.

### 11.10. `DELETE /api/v1/files/{id}`
- **Разрешения:** `FilesWritePrincipal`, owner-only.
- **Поведение/ошибки:** unknown/foreign 404; deleted → 204 idempotent no-op; non-trashed → 409 `conflict`; trashed (включая `release_blocked`) → atomic purge: `refs.decref` (object row lock; ровно один раз), `object_id=NULL`, `status=deleted`, `deleted_at=now`, `updated_at=now`; history fields preserved **включая `infected_at` и `scan_history_verified=false` — purge их не сбрасывает**; deleted остаётся невосстановимым (410).
- **Ответ:** 204 No Content.
- **Конкурентность:** `F xact → File FOR UPDATE → objects row lock (ordered object_id)`; повтор/гонка не декрементируют повторно; rollback при ошибке.
- **Аудит/события:** audit `file.purge`; public `file.purged` payload `{name, trash_batch_id, root_id?}`.

### 11.11. `POST /api/v1/files/{id}/rescan`
- **Разрешения:** `AdminPrincipal`; target любой owner (отдельная административная политика, не требует `files:read:any`).
- **Допустимые состояния:** только `quarantined`; `ready/trashed` → 409 `conflict`; `deleted` → 410 `gone`; unknown → 404; отсутствует quarantine source → 409 `conflict`; busy rescan → 409 `conflict`.
- **Поведение:** см. §15; **постоянный блок D-049-O3:** release в `ready` разрешён только при `files.infected_at IS NULL AND files.scan_history_verified=true` (обычный quarantined, никогда не infected); если `infected_at IS NOT NULL` (файл хотя бы раз получил `infected`, поле монотонно и никогда не сбрасывается) или `scan_history_verified=false` (legacy с неполной историей, fail-closed), clean/skipped **не переводит в ready**: `status` остаётся `quarantined`, обновляются только `scan_status`/`scan_report` (например, `scan_status='clean'`), attach/ref_count не выполняются; повторные/параллельные clean-rescan не сбрасывают `infected_at`/`scan_history_verified`; release требует отдельного решения владельца D-049-O3 и до него запрещён. Release-гейт применяется также к restore (файл/folder batch) и download/preview/thumbnail; ни один путь не обходит постоянный блок. При `scan_status='infected'` в finalize tx: `file.infected_at = COALESCE(file.infected_at, now())`. Иначе (suspicious/error) остаётся `quarantined` с обновлённым report; 200 `FileMetadata` после завершения.
- **Конкурентность:** `NS_SCAN` session advisory **try-lock** на dedicated conn (`pg_try_advisory_lock`; false → 409); scan вне tx; finalize tx `F xact (if folder) → R folder read/check → File FOR UPDATE → H SHA advisory → objects row → objects flock`; release scan lock finally; crash releases.
- **Аудит/события:** audit `file.rescan` (actor admin, target, payload previous/new scan_status/status; no content); public `file.scanned` — ровно одно событие результата rescan (`{scan_status,status,source:"rescan",flags}`; для prior-infected+clean: `status="quarantined"`, `scan_status="clean"`); при block — audit `scan.blocked`; `file.updated` для rescan **не эмитится**; внутренние технические события (`file.ready`/`file.quarantined`/`file.scan_failed`) остаются отдельной internal-лентой (см. §16.2).

---

## 12. Контракт Folders API

### 12.1. Схемы
```json
// FolderSummary
{"id":"uuid","owner_id":"uuid","parent_id":"uuid|null","name":"Docs",
 "created_at":"2026-12-25T10:00:00Z","updated_at":"2026-12-25T10:00:00Z","trashed_at":null}
// FolderDetail = FolderSummary + counts
{"...summary...",
 "counts":{
   "active":{"files_direct":3,"folders_direct":2},
   "trash":{"files_direct":1,"folders_direct":0}
 }}
// FolderTreeNode = FolderSummary + {"children":[FolderTreeNode...]}
```
**Counters (точно):**
- `counts.active.files_direct` — `files` с `folder_id=id` и `status='ready'`;
- `counts.active.folders_direct` — `folders` с `parent_id=id`, `trashed_at IS NULL AND deleted_at IS NULL`;
- `counts.trash.files_direct` — `files` с `folder_id=id` и `status='trashed'`;
- `counts.trash.folders_direct` — `folders` с `parent_id=id`, `trashed_at IS NOT NULL AND deleted_at IS NULL`.
Группы active/trash раздельны (не смешиваются). Только direct children; recursive counters не вводятся (навигация поуровневая; O(subtree) на GET не допускается). `counts` возвращаются только `GET /folders/{id}`; list/tree без counts (без N+1). Учитываются строки owner’а папки; `deleted/staged/quarantined` не входят.

### 12.2. `GET /api/v1/folders`
- **Разрешения:** `FilesReadPrincipal`; scope owner=self. `owner_id` для чужого владельца — только при утверждённой capability `files:read:any` (proposed/open, D-049-O1); до утверждения `owner_id != self` → 403 `forbidden` для всех.
- **Параметры:**
  - `parent_id?`: `root` literal или UUID; **опущено = root** для `status=active`; для `status=trashed` опущено = все trashed-папки scope, `parent_id=root` = корневые trashed, UUID = trashed-дети (parent must exist & belong scope; deleted/foreign → 404). `parent_id=null`/empty literal → 400.
  - `status?`: `active` (default) | `trashed`; deleted не выдаются; invalid → 400.
  - `q?`: trim 1..255; case-insensitive substring `name` (экранирование). В `tree=1` запрещён (400).
  - `sort?`: `name|created_at|updated_at` с optional `-` (default `name` asc); invalid → 400; tiebreak `id` same direction.
  - `cursor?`, `limit?` 1..200 default 50; cursor включает scope/sort/q/parent/status; invalid → 400.
  - `tree?=1`: **режим совместимости** — вложенное активное дерево scope без pagination/счётчиков; несовместим с `parent_id`, `status=trashed`, `q`, `cursor/limit` (400 при конфликте); UI/клиенты используют поуровневый режим `GET /folders?parent_id=...` (утверждённое «дерево загружается по уровням»); full-tree для больших деревьев не рекомендуется (зафиксировано в API_SPEC).
  - `owner_id?`: UUID; требует утверждённой capability `files:read:any` (proposed/open); до утверждения `owner_id != self` → 403 `forbidden` для всех (non-admin также 403); unknown → 404 после capability-проверки; опущено = self.
- **Ответ 200:** `{"items":[FolderSummary...],"next_cursor":"...|null"}`; для `tree=1`: `{"items":[FolderTreeNode...],"next_cursor":null}`.
- **Ошибки:** 400/401/403/404.
- **Конкурентность/аудит:** read-only; без audit/events.

### 12.3. `POST /api/v1/folders`
- **Разрешения:** `FilesWritePrincipal`, owner only (создаёт у себя; owner_id в body запрещён `extra="forbid"`).
- **Request:** `{"name": string, "parent_id"?: uuid | null}`; omit/null = root; `name` → `sanitize_name`; parent active same owner (foreign/trashed/deleted/unknown → 404); unique active conflict → 409 `name_conflict`; invalid → 400.
- **Ответ 201:** `FolderDetail` (counts zero).
- **Конкурентность:** `F xact → parent folder FOR SHARE → insert` (trigger проверяет цикл/owner); unique index race → 409.
- **Аудит/события:** audit `folder.create`; public `folder.created` payload `{owner_id,name,parent_id}`.

### 12.4. `GET /api/v1/folders/{id}`
- **Разрешения:** `FilesReadPrincipal`; owner (admin — свои; чужие только при утверждённой `files:read:any`; по умолчанию foreign → 404).
- **Ответ 200:** `FolderDetail` для active/trashed; deleted → 410 `gone`; unknown/foreign → 404.
- **Конкурентность/аудит:** read-only; без audit/events.

### 12.5. `PATCH /api/v1/folders/{id}`
- **Разрешения:** `FilesWritePrincipal`, owner only.
- **Request (strict, `extra="forbid"`):** `{"name"?: string, "parent_id"?: uuid | null}`, at least one; `name` sanitize; only active folder (trashed → 409, deleted → 410; foreign 404); move: parent active same owner, not self/not descendant (recursive CTE под `F` lock), не в deleted/trashed; `parent_id=null` → root; unique conflict → 409 `name_conflict`; no-op 200 без audit/event.
- **Ответ 200:** `FolderDetail`.
- **Конкурентность:** `F xact → subtree/parent folders FOR UPDATE ordered by id → update`; cycle check under lock; DB trigger defense; direct SQL writers follow lock contract.
- **Аудит/события:** rename → audit `folder.rename`, public `folder.updated` `{changed_fields:["name"],name}`; move → audit `folder.move`, public `folder.moved` `{changed_fields:["parent_id"],parent_id}`.

### 12.6. `POST /api/v1/folders/{id}/trash`
- **Разрешения:** `FilesWritePrincipal`, owner only.
- **Поведение:** unknown/foreign 404; deleted 410; already trashed → 200 idempotent no-op; active:
  - если в поддереве есть `staged/quarantined` файлы → 409 `conflict` (`details.reason="pending_processing"`), rollback;
  - отменить `active` upload_sessions поддерева (`cancelled`, audit `upload.cancelled` reason folder_trashed); новые загрузки невозможны после commit;
  - один batch root folder; рекурсивно активные подпапки → trashed/batch; ready файлы → trashed/batch; ранее trashed/deleted skip.
- **Ответ 200:** `FolderDetail`.
- **Конкурентность:** `F xact → upload_sessions rows FOR UPDATE ordered id (cancel) → folders rows → files rows`; finish, ожидающий `F` в phase A, после commit увидит folder trashed/cancelled и вернёт 409; уже созданные quarantined файлы блокируют trash (409) до завершения scan.
- **Аудит/события:** audit `folder.trash` summary (`trash_batch_id`, affected counts, cancelled_sessions); public `folder.trashed`/`file.trashed` per affected object (payload includes `trash_batch_id`, `cascade_root_id`); audit `upload.cancelled` per cancelled session (reason folder_trashed).

### 12.7. `POST /api/v1/folders/{id}/restore`
- **Разрешения:** `FilesWritePrincipal`, owner only.
- **Поведение/ошибки:** unknown/foreign 404; root `deleted_at IS NOT NULL` → 410 `gone`; root active (`trashed_at IS NULL AND deleted_at IS NULL`) → 200 no-op (дети не затрагиваются); root trashed (`trashed_at IS NOT NULL AND deleted_at IS NULL`) → batch restore `B = folder.trash_batch_id` (NULL → 409 `conflict`); parent root active required (parent trashed → 409 `conflict` `reason=parent_trashed`; parent deleted → 410).
- **Выборка restorable-объектов:** обход только по папкам `deleted_at IS NULL AND trashed_at IS NOT NULL AND trash_batch_id = B` (включая root); файлы `status='trashed' AND deleted_at IS NULL AND trash_batch_id = B` в папках этого обхода. **Пропускаются (skip):** `files.status='deleted'` с сохранённым `B`; папки/файлы с `deleted_at IS NOT NULL` (tombstone с сохранённым `B`); все потомки tombstone; активные/другие batch/вложенные batch. Они не восстанавливаются, не меняют `deleted_at`/`trashed_at`/`trash_batch_id`, не получают новый `ref_count`, маркеры не сбрасываются и они не мешают восстановлению допустимых объектов. Точные фильтры и инвариант CHECK — §6.2.
- **Проверки выбранных (до изменений, под locks):** (1) любой выбранный файл `release_blocked` (включая legacy `trashed` с `scan_status='clean'`) → **409 `release_blocked`** (`details: {reason:"release_blocked", blocked_files:N}`), ничего не восстановлено, все остаются trashed, outbox/audit нет; (2) отсутствующий объект (`object_id IS NULL`/`store.exists=false`) → 410 `gone`; (3) конфликт имени любого выбранного потомка с active/ready namespace или между выбранными → 409 `name_conflict` (`details {field:"name",kind:"file|folder",name:"..."}`); имена deleted/tombstone не участвуют. **Любая ошибка → rollback всей tx: атомарно, никаких частично восстановленных объектов/частично снятых ограничений.**
- **Изменения:** только выбранные folders → `trashed_at=NULL`, `trash_batch_id=NULL`, `deleted_at` остаётся NULL; только выбранные files → `status='ready'`, `trashed_at=NULL`, `trash_batch_id=NULL`, `deleted_at` остаётся NULL; `object_id`/`ref_count` не меняются; `infected_at`/`scan_history_verified` не меняются. Tombstone никогда не получает `trashed_at=NULL` (CHECK `deleted_at IS NULL OR trashed_at IS NOT NULL`). Ранее/отдельно trashed (другой batch) остаются без изменений.
- **Ответ 200:** `FolderDetail`.
- **Конкурентность:** `F xact → folders/files FOR UPDATE ordered by id` (root + выбранные); под locks перечитать статусы/deleted_at/trash_batch_id/маркеры; конкурентный purge может перевести строку в deleted до взятия lock — тогда она исключается как purged/skip; конкурентный rescan/trash/restore не обходит гейт; object existence checks; все проверки до изменений; rollback all-or-nothing.
- **Аудит/события:** audit `folder.restore` summary; public `folder.restored`/`file.restored` только для фактически восстановленных (выбранных) объектов; skipped deleted/tombstone не эмитят restored-события.

### 12.8. `DELETE /api/v1/folders/{id}`
- **Разрешения:** `FilesWritePrincipal`, owner only.
- **Поведение:** unknown/foreign 404; deleted → 204 idempotent no-op; active непустая (любые rows files/folders) → 409 `conflict`; active empty → tombstone (`trashed_at=now`, `deleted_at=now`, batch); trashed → cascade logical purge: active sessions → 409; non-trashed/deleted files → 409 rollback; trashed files purge (decref once, object_id NULL, status deleted, deleted_at now); folders deleted_at now; deleted skip; everything else history preserved; 204.
- **Ответ:** 204.
- **Конкурентность:** `F xact → upload_sessions rows → folders/files rows FOR UPDATE ordered id → objects rows ordered object_id`; rollback all-or-nothing; repeat idempotent.
- **Аудит/события:** audit `folder.purge` summary; public `folder.purged`/`file.purged` per affected object (payload batch/cascade context).

---

## 13. Пагинация, поиск, сортировка, фильтры

- **Cursor:** opaque base64url JSON `{"v":1,"sort":<sort>,"value":<value>,"id":<uuid>,"scope":"<sha256 of canonical filters+owner>"}`; keyset comparisons `(sort_value, id)`; invalid/mismatch → 400 `validation_error`; no OFFSET.
- **Limit:** 1..200, default 50 (files и folders); `limit>200`/`0`/non-int → 400.
- **Sort files:** `name`, `size`, `created_at`, `updated_at`; optional `-` (DESC); default `-created_at`; tie `id` same direction. **Sort folders:** `name`, `created_at`, `updated_at`; default `name` asc. Whitelist only; unknown/`priority` → 400.
- **Search:** `q` — case-insensitive substring по имени (files/folders), 1..255 после trim; экранировать `%`, `_`, `\` (`ESCAPE '\'`); пустой/пробельный → 400. Поиск по содержимому не выполняется.
- **Filters:** `folder_id`/`parent_id` (root/UUID/omit semantics §11/§12), `status` (files: ready/trashed/quarantined-admin; folders: active/trashed), `mime` exact; deleted/staged не выдаются; `owner_id` — только при утверждённой capability `files:read:any` (proposed/open, D-049-O1; по умолчанию `owner_id != self` → 403).
- **Trash mode:** `status=trashed` (files/folders) — отдельный режим; для files `folder_id` omitted = all trashed, `root`= root trashed, UUID= folder; для folders `parent_id` omitted = all trashed, `root`= root trashed; active and trash counters separate.
- **Tree:** поуровневая загрузка `GET /folders?parent_id=...` с cursor/limit (основной режим); `tree=1` — совместимый полный активный вложенный снимок без пагинации/счётчиков (не используется UI; ограничение на большие деревья зафиксировать).
- **Performance:** keyset indexes §4; `q`/name sort без отдельного trigram-индекса (приемлемо для personal server; при необходимости отдельная согласованная миграция); no N+1 counters.

---

## 14. Download, HTTP Range и ETag

- Только `ready`; проверка ownership/status на каждом запросе; quarantined/blocked → 403 `scan_blocked`; trashed → 409; deleted → 410; foreign → 404.
- `ETag = "<sha256>"` (strong); `Accept-Ranges: bytes`; `Content-Range`/`Content-Length`; `Content-Disposition: attachment` с RFC 5987 `filename*`; MIME из `mime_type` (сигнатурный scan).
- `If-None-Match` → 304 (приоритет над Range; `*` → 304); `If-Range` strong ETag match → 206, иначе полный 200; weak/date не поддерживаются; 416 с `Content-Range: bytes */<size>` и envelope `range_not_satisfiable` для malformed/multi/неудовлетворимого диапазона/пустого файла с Range; `bytes=end` clamp; `bytes=-suffix`.
- HEAD: поддерживается additive: headers/статусы/304 как GET, без тела; Range игнорируется; не занимает stream slot/audit.
- Streaming: `open_range`/`iter_file_chunks` 8 MiB чанки; file close; no whole-file RAM; object immutable.
- Audit: `file.download` sync per GET stream (actor/target/file id/name/range/bytes_expected, request_id/ip/user_agent; no content); no batching (lossless).
- Limiter: Redis Lua semaphore 4/user (`dl:<user_id>` sorted set, lease 120s + heartbeat, release finally; TTL key; multi-worker; Redis error → fail-open + warning per SECURITY §9; 429 `rate_limited` + Retry-After + headers). If owner opts to defer limiter — explicitly record SECURITY gap; default recommendation — implement in 5.4.1.

---

## 15. Preview, thumbnails и rescan

### 15.1. Preview/thumbnails
- **Ленивая генерация по запросу** в threadpool (`PreviewGenerator`, `preview.py`); Worker не требуется; результаты кэшируются.
- **Версия генератора и инвалидация:** `PREVIEW_GENERATOR_VERSION` (integer; bump при изменении tools/параметров DPI/max_pages/thumb size/алгоритма). Пути кэша:
  - `metadata/previews/<sha>/v<gen>/...` (PDF: `page-0001.webp` + `.complete`; image: `image.webp`);
  - `metadata/thumbnails/<sha>/v<gen>/thumb-320.webp`;
  - манифест `manifest.json` внутри версии (`generator_version`, `source_sha256`, `created_at`, `tool_versions`);
  - cache hit только при наличии манифеста совпадающей версии и `.complete`/файла; иначе regenerate во временный каталог и атомарная публикация; старые версии удаляются best-effort после успешной публикации; `preview_available` = capability (`ready` + release_allowed `infected_at IS NULL AND scan_history_verified=true` + previewable), не зависит от кэша; для `release_blocked` = false.
- **Политика доступа:** та же авторизация/статус, что download (`FilesReadPrincipal`; owner; admin — только свои без утверждённой `files:read:any`; только ready+release_allowed; **ready+release_blocked → 409 `release_blocked`** до чтения/генерации/кэша; quarantined/trashed/deleted ошибки; foreign 404; object missing 410; unsupported 415; tool unavailable/timeout 503).
- **Форматы и safe content:** PDF/image → WebP; text → `text/plain; charset=utf-8` (лимит 256 KiB, errors replace, без HTML); SVG/HTML/RTF/unknown → 415; raw PDF/HTML/SVG никогда не отдаются как active.
- **Заголовки:** CSP `sandbox; default-src 'none'`, `X-Content-Type-Options: nosniff`, `Content-Disposition: inline`, `Cache-Control: private, max-age=300`, `ETag` с версией и `If-None-Match` → 304.
- **Concurrency:** PG session advisory `preview:<sha>` на dedicated `NullPool` connection; DB locks не держатся во время `mutool`/`vips`; timeout 120с; лимиты входа 512 MiB; per-SHA lock исключает гонки публикации/удаления директорий.

### 15.2. Rescan
- Только `AdminPrincipal`; target любой owner; только `quarantined`.
- **Lock/транзакции:** `NS_SCAN` session advisory try-lock (`pg_try_advisory_lock`; занят → 409); чтение file/quarantine без tx; `scan_file` вне tx (fail-closed, `structural.py:74`, `ready_allowed:70`); finalize tx: `F xact (if folder) → folder check → File FOR UPDATE → verify status still quarantined → update report/status/mime`; **в этой же tx под File FOR UPDATE:** если `report.scan_status == 'infected'` → `file.infected_at = COALESCE(file.infected_at, now())` (постоянный признак; никогда не сбрасывается); `release_blocked = (file.infected_at IS NOT NULL) OR (NOT file.scan_history_verified)` — постоянный блок; если `release_blocked` истинно, clean-результат лишь обновляет report/status (`scan_status='clean'`), но не разрешает attach. Если `report.ready_allowed AND file.infected_at IS NULL AND file.scan_history_verified AND file.object_id IS NULL AND file.status='quarantined'`:
  - `locking.lock_sha(session, sha)` → object lock-or-insert/FOR UPDATE → verify/seal (seal под SHA lock после рефакторинга!) → `refs.incref` **ровно один раз** → `file.object_id=obj.id`, `status='ready'`, scan fields → public `file.scanned` (`release_blocked=false`), internal `file.ready`, audit `file.rescan`; commit.
  - иначе: blocked report/status/outbox (`file.quarantined`/`file.scan_failed` internal + public `file.scanned` with `release_blocked`), audit `scan.blocked` при block, `file.rescan`; без object/ref_count; commit; `infected_at`/`scan_history_verified` не изменяются (кроме установки `infected_at` при infected).
- **Переходы/ответы:** таблица §5.1; `ready/trashed` 409; deleted 410; quarantine missing 409; infected никогда не ready; повторный rescan после ready 409; параллельный 409; **инвариант D-049-O3 (постоянный):** если `infected_at IS NOT NULL` (файл хотя бы раз получил `infected`) **или** `scan_history_verified=false` (legacy с неполной историей), файл **никогда** не переходит в `ready` в результате последующих rescan; clean/skipped обновляет `scan_status/report` (например, `scan_status='clean'`), но `infected_at`/`scan_history_verified` не сбрасываются, attach/ref_count не выполняются, download blocked; повторные clean-rescan не снимают запрет; release требует отдельного решения владельца D-049-O3 и до него запрещён. Clean/skipped (off dev) → ready только если `infected_at IS NULL AND scan_history_verified=true` (обычный quarantined, никогда не infected). Все результаты в audit `file.rescan` (payload previous/new scan_status/status, result, release_blocked; без содержимого); `file.updated` не эмитится.
- **Использование существующих функций:** `scan_file` — безопасно; `refs.incref/decref`, `locking.lock_sha`, `_attach_object` (с guard) — переиспользовать; `complete_promote` — добавить guard status/object_id и использовать; `rescan` (`service.py:326-339`) — переписать/заменить (не финализирует, не блокирует); `_finalize_blocked` — убрать внутренний commit или добавить флаг; `promote` — разбить на phase A (quarantine+commit), scan, phase B (folder guard+seal+attach+commit), сохранив существующий API/поведение для тестов; `seal_from` в promote/complete_promote выполнять под SHA advisory (сейчас `service.py:205` до lock в `_attach_object:356` — исправить).

---

## 16. Audit Log и Outbox

### 16.1. Публичная таксономия (согласовано заказчиком)
| Событие | aggregate | Когда | Payload (без содержимого/секретов) |
|---|---|---|---|
| `file.created` | file | promote phase A создаёт File; **новое публичное событие Stage 5.4, в текущем коде отсутствует** (будет добавлено при реализации) | `{file_id, folder_id, name, status:"quarantined", size}` |
| `file.updated` | file | PATCH rename/изменение метаданных; **не эмитится при scan/rescan** | `{changed_fields:["name"], name}` |
| `file.moved` | file | PATCH folder_id | `{folder_id}` |
| `file.trashed` | file | file/folder cascade trash | `{name?, folder_id, trash_batch_id, cascade_root_id?}` |
| `file.restored` | file | file/folder restore | `{folder_id, trash_batch_id, cascade_root_id?}` |
| `file.purged` | file | file/folder purge | `{name, trash_batch_id?, cascade_root_id?}` |
| `file.scanned` | file | публичное событие результата сканирования: завершение upload scan и rescan (ровно одно на завершённый scan); для prior-infected/legacy-unverified+clean: `status="quarantined"`, `scan_status="clean"`, `release_blocked=true` (не ready; постоянный признак не сбрасывается) | `{scan_status, status, source:"upload"|"rescan", release_blocked: bool, flags?}` |
| `folder.created` | folder | POST folder | `{owner_id, parent_id, name}` |
| `folder.updated` | folder | PATCH rename | `{changed_fields:["name"], name}` |
| `folder.moved` | folder | PATCH parent_id | `{parent_id}` |
| `folder.trashed` | folder | folder trash (root + affected folders) | `{parent_id, trash_batch_id, cascade_root_id?}` |
| `folder.restored` | folder | folder restore | `{parent_id, trash_batch_id, cascade_root_id?}` |
| `folder.purged` | folder | folder purge/tombstone | `{trash_batch_id?, cascade_root_id?}` |

### 16.2. Внутренние технические события сканирования и их отделение от публичной ленты
**Фактическое состояние текущего кода (`main` 82155e0):** таблица `events` (`backend/app/events/models.py:12-50`; outbox writer `app/events/outbox.py:18-37`) содержит только `seq, id, type (text), schema_version, aggregate_type, aggregate_id, user_id, payload, created_at, published_at`. **В схеме нет поля категории/видимости/канала события (`visibility`/`event_class`/`channel`)**, нет отдельной internal-таблицы/потока; `type` — свободная строка. Поэтому **сейчас нельзя достоверно, на уровне схемы, отличить internal от public**; любой «allowlist имён» — лишь неформальное соглашение, а не реализованный механизм.

Фактически в outbox сейчас эмитятся:
- внутренние технические scan-события: `file.scan` (`storage/service.py:181-188`; API §4.5; тесты `test_uploads_hooks.py:387,912`), `file.ready` (`service.py:388`), `file.quarantined`/`file.scan_failed` (`service.py:265`);
- публичные события корзины, совпадающие с утверждённым публичным списком: `file.trashed`, `file.restored`, `file.purged` (`storage/trash.py:43,75,107`; тест `test_storage_lifecycle.py:71`).
- **`file.created`, `file.updated`, `file.moved`, `file.scanned`, `folder.created/updated/moved/trashed/restored/purged` в текущем коде НЕ существуют**; это новые публичные события, которые будут добавлены при реализации Stage 5.4; `file.created` — публичное (не internal), не приписывать его текущему коду.

**Правила (без изменения схемы на этапе 5.4.0):**
- Существующие события не переименовываются и не удаляются молча; internal scan events `file.scan`, `file.ready`, `file.quarantined`, `file.scan_failed` не публикуются в публичной ленте/WS/SSE.
- Публичные события Stage 5.4: `file.created`, `file.scanned`, `file.updated`, `file.moved`, `file.trashed`, `file.restored`, `file.purged`, `folder.*`; `file.purged` — единственное публичное имя purge (`file.deleted` не используется); `file.scanned` — публичный результат scan/rescan (ровно одно на завершённый scan); `file.updated` для scan/rescan **не эмитится** (только PATCH rename/metadata); `file.created` не входит в internal.
- **Обязательное проектное решение этапа 7 (сейчас НЕ реализовано, не выдавать за готовое):** до публикации событий во внешнюю ленту/WS/SSE этап 7 (Outbox relay/Event Manager) обязан ввести явную классификацию события, а не полагаться только на неформальный список имён. Предлагаемое совместимое решение (требует отдельного ADR/миграции на этапе 7): добавить к `events` явный типизированный признак категории/видимости (например `event_class text NOT NULL CHECK (event_class IN ('public','internal'))` с backfill: существующие `file.scan/ready/quarantined/scan_failed` → `internal`, `file.trashed/restored/purged` → `public`, новые события получают класс в реестре) **или** отдельный internal outbox-поток/таблицу; relay публикует только `public`, а internal остаётся внутренней оркестрацией. До появления такого признака нельзя строить публичный контракт на allowlist имён; в Stage 5.4 (без миграции) допускается только фиксация имён/классов в реестре событий и явное требование к relay не публиковать internal; это временное ограничение, а не полноценная маркировка.
- Тесты существующих internal-событий сохраняются/обновляются осознанно; при реализации 5.4 новые публичные события добавляются в той же транзакции с изменениями; дублирование public в internal не допускается.

### 16.3. Audit Log (существующий `audit/recorder.py`)
- Действия: `file.download`, `file.rename`, `file.move`, `file.trash`, `file.restore`, `file.purge`, `file.rescan`, `scan.blocked`; `folder.create`, `folder.rename`, `folder.move`, `folder.trash`, `folder.restore`, `folder.purge`; `upload.cancelled` (reason folder_trashed).
- Поля: `actor_type` user/system, `actor_id=principal.user_id` (admin действия — admin id), `target_type` file/folder/upload_session, `target_id`, `result`, `payload` только безопасные метаданные (`changed_fields`, name, folder_id, parent_id, trash_batch_id, affected counts, range/bytes_expected для download, scan_status/status для rescan), `request_id`, `ip`, `user_agent`. Запрещены содержимое файлов, секреты, токены.
- Каскадные folder-действия: одна сводная audit-запись `folder.*` с counts/batch; per-object детализация — в outbox событиях (без раздувания audit); при необходимости аудит-детализация по batch id.
- Download: синхронный audit на каждый GET-стрим (lossless); батчинг не вводится (нет durable batch-механизма; Redis-buffer теряет записи и противоречит «Redis не истина»); отказные 401/403/404 не аудируются; HEAD не аудируется.
- Все audit/outbox — в той же транзакции с изменением; rollback откатывает всё; тесты отсутствия секретов/содержимого.

---

## 17. Транзакционные границы, блокировки и идемпотентность

### 17.1. Primitives
- **PG transaction advisory (two-int namespace):** `pg_advisory_xact_lock(ns, hashtext(key))`; namespace constants: `FOLDER_TREE`, `QUOTA`, `SHA`, `ADMIN` (существующие), `UPLOAD`, `SCAN`, `PREVIEW` (session). Two-int keys не пересекаются с one-key advisory.
- **PG session advisory:** `pg_advisory_lock(ns, hashtext(key))` на **dedicated connection** из отдельного `NullPool` lock engine (не из основного `db_pool_size=5/max_overflow=5`), auto-unlock/close в finally; crash → PostgreSQL releases; не держать открытую транзакцию на lock connection. Ключи:
  - `UPLOAD`: `upload:<upload_id>` — finish/cleanup (заменяет `upload_lock.py` filesystem flock);
  - `SCAN`: `scan:<file_id>` — rescan (try-lock);
  - `PREVIEW`: `preview:<sha>` — preview/thumbnail.
- **Row locks:** `FOR UPDATE`/`FOR SHARE` от строк в порядке: `jobs` (ordered `job_id`, только job-scoped tx) → `upload_sessions` (ordered id) → `folders` (ordered id) → `files` (ordered id) → `objects` (ordered object_id). `refs.lock_object` — `objects` row. `jobs` row всегда `FOR UPDATE` в транзакциях Job Manager/Worker, меняющих lease/status/attempt, и удерживается до commit/rollback; в многозадачных tx все `jobs` блокируются в порядке `job_id`.
- **Release-гейт (D-049-O3):** проверка `release_allowed = (infected_at IS NULL AND scan_history_verified=true)` и переход/выдача выполняются под `File FOR UPDATE` (и `F` lock для folder/multi-row) в одной транзакции; для folder batch restore все файлы batch блокируются `FOR UPDATE` в порядке id до проверки, любая блокировка → rollback всей tx (никаких частично восстановленных объектов/снятых ограничений); rescan-finalize и restore сериализуются на одних и тех же строках; никакой путь не обновляет `infected_at`/`scan_history_verified` на очистку.
- **Job-scoped транзакции (Gate 1/2/3, retry, cancel?):** `jobs` row `FOR UPDATE` (`J`) берётся первым; `F` — до чтения folders/files; затем `files` ordered id `FOR SHARE` (проверка/чтение) или `FOR UPDATE` (переход); `H`/`O` — только когда нужен доступ к объекту (Gate 2 open/hardlink, promote outputs). `J` удерживается до commit/rollback; при ошибке/rollback все блокировки снимаются автоматически. Job-only операции (heartbeat, recovery sweep, cancel) берут только `J`; операции над файлами/папками не берут `J`; FK на `jobs` из `files.origin_job_id`/`job_outputs` пишутся только внутри job-scoped tx, уже держащих `J` (или при вставке новой job-строки).
- **Filesystem locks:** для новой функциональности не используются; `ObjectStore._locked` остаётся кратким локальным flock внутри объекта (существующий storage backend), DB SHA/object locks обеспечивают межхостовую сериализацию для одного SHA; зафиксировать ограничение shared storage FS.

### 17.2. Единый порядок
```
Session advisory:  U(upload) | V(scan) | P(preview)     (взаимоисключающие; не смешивать U с V/P)
Job-scoped tx:     J(jobs rows FOR UPDATE, ordered job_id) → F(folder-tree xact advisory) → S → R → X → Q → H → O → G
Non-job file/folder tx: F(folder-tree xact advisory) → S → R → X → Q → H → O → G
Row locks:         J → S(upload_sessions) → R(folders) → X(files) → O(objects rows)
Xact advisory:     F(folder-tree), Q(quota), H(SHA); session U/V/P
```
- `Q` — xact advisory quota; `H` — xact advisory SHA; `G` — brief local flock.
- **F:** first folder-tree lock in any transaction touching folders/files tree; job-scoped tx may take `J` row lock before `F` (never read/lock folders/files before `F`); `F` is never acquired after `S/R/X`.
- **J:** only in job-scoped transactions, `jobs FOR UPDATE`, all touched jobs ordered by `job_id`; never acquired after `F/S/R/X`.
- **Сценарии:**
  - **upload pre-create:** `F` (xact, first) → folder check (R read) → `Q` → insert upload_session → commit (F/Q release).
  - **upload finish:** `U` (session lock, dedicated conn) → phase A tx: `F` → `S` FOR UPDATE → folder recheck (R read/`FOR SHARE`) → `Q` → promote phase A insert File/session finished/outbox → commit A (F/S/Q release, U held) → scan outside tx → phase B tx: `F` → `X` FOR UPDATE (File) → folder recheck → `H` → `O` → `G` (attach/ref_count+1) → commit B → release U.
  - **upload cleanup/expire:** `U` → tx `S` FOR UPDATE → recheck status/expires_at → cleanup/expire → commit.
  - **upload terminate/post-receive:** tx `S` FOR UPDATE only (без U/F) — finish не держит S при ожидании F, поэтому deadlock исключён.
  - **file rename/move:** `F` → `S`? нет; `R` (source/target folders ordered) → `X` File FOR UPDATE → commit.
  - **file trash/restore/purge:** `F` → `R` parent (if any) → `X` File FOR UPDATE → (purge: `O` ordered object_id) → commit.
  - **folder create/move:** `F` → `R` parent/subtree FOR UPDATE → insert/update (trigger) → commit.
  - **folder trash/restore/purge:** `F` → `S` upload_sessions FOR UPDATE ordered id (trash cancel; purge check) → `R` folders subtree FOR UPDATE ordered id → `X` files subtree FOR UPDATE ordered id → (purge: `O` objects ordered object_id) → commit.
  - **rescan:** `V` try-lock → read/quarantine check → scan outside tx → finalize tx `F` → `R` folder check → `X` File FOR UPDATE → `H` → `O` → `G` → commit → release V.
  - **preview/thumbnail:** `P` lock → generate (no DB locks/tx) → short read tx; release P.
  - **GC:** `H` → `O` → `G` (unchanged); purge takes `O` without H (H only in promote/GC; purge never waits H after O) — no cycle.
  - **Users Admin quota:** `admin advisory` → `users row` → `Q` → `refresh_tokens` (unchanged; no F/S; no cycle: F waits Q but admin doesn't wait F).
  - **Job Gate 1 (`validating→processing`):** `J` FOR UPDATE (jobs row) → `F` → `X` files FOR SHARE ordered file_id → update job status/error/outbox → commit.
  - **Job Gate 2 (pre-read):** `J` FOR UPDATE → `F` → `X` files FOR SHARE ordered file_id → `H` SHA advisories sorted → `O` objects FOR SHARE ordered object_id → open fd/hardlink (no copy) → commit/release.
  - **Job Gate 3 (promote):** `J` FOR UPDATE → `F` → `X` input files FOR SHARE ordered id → `H` output SHA advisory / `O` output objects → `G` → insert outputs/files/job_outputs + job status/outbox → commit.
  - **Job retry (`failed/cancelled→queued`):** `J` FOR UPDATE → `F` → `X` files FOR SHARE → update job/outbox → commit. **Heartbeat/cancel/recovery/retry-sweep:** `J` FOR UPDATE (or conditional UPDATE on jobs) only; batch aggregation locks all touched jobs ordered job_id (no F unless files touched: then all J first, then F).
  - **deadlock proof:** finish never holds S while waiting F (S acquired after F; U before F); folder ops hold F→S→R→X; cleanup U→S; terminate S only; pre_create F→Q; rescan V→F→X→H→O; GC H→O; job-scoped tx hold J→F→X→H→O; job-only ops hold J only; no transaction that holds F/S/R/X waits on J (FK inserts into jobs/job_outputs only inside job-scoped tx after J, or new job rows), so no F→J edge; partial order is acyclic: J→F→S→R→X→Q→H→O→G; Q after S/R; H→O; no edge O→H, X→F, F→J, or O→J; verified. Recovery/heartbeat may wait on J held by Gate 2 only for short open/hardlink (no copy), and Gate 2 may wait on J held by recovery; neither holds F/X while waiting J.
- **Phase split promote:** `StorageManager.promote` refactor into phase A (`begin_promote` creates quarantine link/File quarantined/upload_session/outbox, no attach), scan, phase B (`finalize_scan` with optional folder guard under F; `_attach_object` under H; `commit`); existing `promote` keeps behavior for tests via wrapper; `complete_promote`/recovery use same finalize path with guards; `refs.incref` exactly once; seal under H; `rescan` uses scan + finalize.
- **Idempotency:** trash/restore/delete repeats defined per resource (file trash 200; file restore 200; file delete 204; folder trash/restore 200; folder delete 204); rescan ready/trashed 409, parallel 409; upload finish existing idempotency preserved; retry promote/recovery guarded by status/object_id; no duplicate ref_count/events/audit on no-op; creation endpoints natural idempotency via unique constraints (name conflicts 409, folders unique).

---

- **D-049-O3 в транзакциях/блокировках:** finalize rescan/upload scan выполняется в одной транзакции под `NS_SCAN` lock (rescan), `F` xact (если folder), `File FOR UPDATE` (или создание в promote phase B под File row); `infected_at` выставляется монотонно (`COALESCE(infected_at, now())`) при `scan_status='infected'` и **не имеет пути сброса** ни в rescan, ни в trash/restore/purge/cleanup; `scan_history_verified` выставляется только миграцией/созданием файла, rescan его не меняет. Параллельные rescan исключены try-lock (409), конкурентные trash/purge/restore/upload сериализуются `F`/File row locks; проверка `release_blocked` и attach выполняются в одной tx с перечитыванием `infected_at`/`scan_history_verified` под `File FOR UPDATE` — обойти запрет повторными/параллельными rescan или гонкой нельзя. Clean-результат обновляет только `scan_status/report/mime` (и outbox/audit), но никогда не очищает `infected_at`/`scan_history_verified` и не вызывает `_attach_object`/`refs.incref`.

---

## 18. Ошибки API и HTTP-коды

| HTTP | code | Применение |
|---|---|---|
| 400 | `validation_error` | невалидные тело/параметры/cursor/limit/sort/Range? (Range 416), conflict body extra fields |
| 401 | `unauthorized` | нет/невалидные credentials/токен/key |
| 403 | `forbidden` | нехватка role/scope/capability (`owner_id != self` без утверждённой `files:read:any`; `status=quarantined` non-admin); quarantined download → `scan_blocked` (403); foreign by id → 404 |
| 403 | `scan_blocked` | download/preview/thumbnail quarantined/infected/suspicious/error/pending |
| 404 | `not_found` | unknown/foreign object (IDOR-safe); target folder unavailable/foreign/deleted/trashed for move/restore source; unknown owner_id |
| 409 | `conflict` | invalid state transitions (trash non-ready; restore deleted parent; rescan ready/trashed/parallel; folder not empty active; folder trash pending_processing; active uploads on purge; pre-finish folder unavailable/cancelled) |
| 409 | `name_conflict` | duplicate active file name in folder; duplicate active folder name in parent; restore conflict |
| 410 | `gone` | deleted file/folder metadata/operations; object/GC missing; restore into deleted parent; object gone on restore |
| 415 | `unsupported_media_type` | preview/thumbnail unsupported format (SVG/HTML/RTF/text thumbnail etc.) |
| 416 | `range_not_satisfiable` | malformed/multi/unsatisfiable Range; `Content-Range: bytes */size` |
| 429 | `rate_limited` / `quota_exceeded` | download concurrency limiter / upload quota (uploads hooks) |
| 503 | `service_unavailable` | preview tools unavailable/timeout; DB/Redis dependency degraded as appropriate |
| 500 | `internal` | непредвиденная ошибка; request_id только |

Ошибки не раскрывают пути FS/стек/SQL/содержимое; envelope единый (`API_SPECIFICATION.md §2`); `request_id` везде; 404/403 порядок — §10/§13.

---

## 19. Требования к миграциям

### 19.1. Migration `0004_files_trash_batches_soft_delete_and_cycle_guard`
- **Порядок upgrade:**
  0. **в начале той же транзакции:** `LOCK TABLE files, folders IN ACCESS EXCLUSIVE MODE` (сериализует DDL+backfill и блокирует конкурентные INSERT/UPDATE/DELETE до commit; обязательно сочетать с §19.3 write fence до и после commit — один table lock не защищает от старого writer, который вставит строку после commit);
  1. `CREATE TABLE trash_batches` (+ grants/index);
  2. add nullable columns `folders.trash_batch_id/deleted_at`, `files.trash_batch_id`, **`files.infected_at timestamptz NULL`**, **`files.scan_history_verified boolean NOT NULL DEFAULT true`**;
  3. backfill legacy per-object batches (§4.2) DO-block; **backfill D-049-O3 (fail-closed для всех legacy status):** `UPDATE files SET infected_at = COALESCE(updated_at, created_at, now()) WHERE scan_status='infected' AND infected_at IS NULL; UPDATE files SET scan_history_verified=false;` (все существующие строки: `staged`, `quarantined`, `ready`, `trashed`, `deleted`; default `true` остаётся только для новых строк, создаваемых **новой версией под новым инвариантом**; сам DEFAULT не является доказательством — см. §19.3). `scan_status='clean'` **не является доказательством** отсутствия прошлого infected; без неизменяемой истории сканирований доказать это нельзя ни для одного legacy-статуса; `infected_at` для не-infected legacy не выдумывается (NULL); `updated_at/created_at` — оценка времени инфекции, не доказательство даты; проверка counts/инвариантов в той же транзакции до commit: `SELECT count(*) FROM files WHERE scan_history_verified=true` = 0 и число строк `files` равно зафиксированному до миграции; любое нарушение → `RAISE EXCEPTION`/rollback всего migration tx;
  4. add CHECK constraints (после backfill);
  5. create partial unique `ux_folders_active_name`; drop old `uq_folders_owner_parent_name` (в одной tx; индексы);
  6. create indexes;
  7. pre-check существующих циклов; create function/trigger `folders_no_cycle`;
  8. grants.
- **Проверка данных:** preflight SQL — нет циклов в folders, нет duplicate (owner,parent,name) среди active (после partial index), legacy backfill counts; abort migration при нарушении.
- **Блокировки/риски:** ADD COLUMN — короткий metadata lock; CREATE INDEX/UNIQUE — write lock на таблицу (данные небольшие; при необходимости CONCURRENTLY вне tx — решение при применении); backfill построчный; trigger создание метаданных; production — только после бэкапа/согласования.
- **Downgrade:** drop trigger/function, indexes, partial unique; attempt recreate old `uq_folders_owner_parent_name` **может упасть при дубликатах имён среди trashed/deleted** — precheck/resolve duplicates or require backup/restore; drop checks/columns/table (включая `infected_at`/`scan_history_verified` — теряется постоянный признак; backup обязателен); provenance теряется. Migration cycle тест на чистых данных; downgrade-тест с legacy data.
- **Тесты:** head 0004/revisions 4; upgrade from 0003 seeded with legacy trashed file/folder → separate batches (folder restore only folder; no file resurrection); **D-049-O3 backfill:** legacy `scan_status='infected'` (любой status) → `infected_at NOT NULL`; **все** legacy `staged/quarantined/ready/trashed/deleted` → `scan_history_verified=false` (clean НЕ доказательство); legacy clean-quarantined never auto-ready; legacy ready → download/preview/thumbnail 409 `release_blocked` и `processing_allowed=false`; legacy trashed (включая clean) restore → 409 `release_blocked` без изменений, batch restore атомарно 409; legacy deleted → 410, маркеры сохраняются; **folder batch restore selection:** purged `files.status='deleted'` с сохранённым `trash_batch_id` и tombstone `folders.deleted_at IS NOT NULL` с сохранённым batch исключаются из restore, не переводятся в active/ready, не получают ref_count, не блокируют восстановление допустимых объектов; CHECK `folders.deleted_at IS NULL OR trashed_at IS NOT NULL` остаётся валиден; backfill counts invariant `scan_history_verified=true` = 0; checks; partial unique behavior; trigger self/cycle/owner; downgrade; indexes `EXPLAIN`/query tests; **deployment/write-fence тесты §19.3/§21.6:** старый API/tusd hook/scanner/worker не может писать после fence, конкурентный INSERT не проскакивает backfill, invariant count fail→rollback, частичный rollout не снимает maintenance, rollback не выставляет legacy `true`.
- **Применение при существующих заданиях/legacy:** 0004 (или additive 0005 с тем же backfill) — **не online rolling migration**: обязательна stop-the-world процедура с глобальным write fence, остановкой **всех** старых API/tusd/hooks/workers/scanner/recovery/preview до миграции и удержанием fence до полного rollout новой версии (§19.3). После backfill все незавершённые `queued/validating/retrying/processing` задания при следующем gate/попытке получают `failed` `release_blocked` (`retryable=false`), содержимое не читается/не публикуется; in-flight zombie с истёкшим lease не может promote (Gate 3, §23). Миграция не создаёт job-записи и не удаляет outputs. Если применён 0005 — те же тесты/процедура/тесты конкурентного INSERT и старого writer.
- **Не требуется:** таблица lock’ов (PG advisory), `files.deleted_at` (уже есть), изменение FK, новые quota/таблицы. **Согласование:** migration 0004 (включая новые поля `infected_at`/`scan_history_verified`) не применять без отдельного утверждения владельцем; если 0004 уже применена к моменту решения — новые поля требуют отдельной additive-миграции (0005) с тем же backfill/fail-closed.

### 19.2. Deployment-предусловие (не миграция)
Default compose (`deploy/compose/compose.yml:108-112`) имеет API `:ro` для objects/quarantine/trash/metadata, что противоречит `STORAGE.md §1` и блокирует существующий promote/upload lock/preview/rescan. До production-приёмки 5.4.4–5.4.5 необходимо согласованное изменение compose/STORAGE (API rw на metadata/quarantine/trash/objects по фактическим потребностям либо перенос генерации/promote в Worker этапа 6+). В test/dev/tus профилях rw уже есть.


### 19.3. Безопасная процедура применения 0004/0005 (co-ordinated global write fence, stop-the-world)

**Почему обычный rolling deploy запрещён:** старые версии не знают `infected_at`/`scan_history_verified`, создают новые `files` с `DEFAULT true` и могут выставить `scan_status='clean'` без `infected_at`. Если старый writer работает после backfill (или вставит строку после commit), появляется строка `scan_history_verified=true` без проверенной истории. `DEFAULT true` сам по себе **не гарантирует** историю: он допустим только для строк, созданных новой версией при активном новом инварианте и после остановки всех старых writers. Поэтому миграция выполняется при полном write fence и простое записи/обработки; снятие fence — только после успешного rollout всех компонентов новой версии.

**Полный перечень writers, которые нужно остановить/заблокировать:** все API-инстансы (все реплики, не rolling); tusd и его upload hooks (`pre-create`, `pre-finish`, `post-finish`, `post-terminate`); все Celery workers семейств (`office`, `pdf`, `ocr`, `image`, `text`, `maintenance`), включая scanner/rescan, upload-finish/promote, cleanup/staging, GC, preview/thumbnail, recovery/lease sweep, retry sweep, startup reconciliation; `scheduler`/Celery Beat; Event Relay/процессы API, создающие `files`/`objects`/`upload_sessions`/`jobs`/outbox; старые admin CLI/скрипты/background-задачи, способные INSERT/UPDATE `files`, `folders`, `upload_sessions`, `jobs`, `objects`; отдельные preview/thumbnail генераторы (пишут metadata-кэш). Read-only backups/мониторинг допустимы, только если не пишут связанные таблицы/FS. При сомнении процесс останавливается.

**Точный порядок (при любой ошибке — fail-safe, см. ниже):**
0. **Preflight/backup:** утверждённая migration 0004/0005 (или additive 0005), успешные migration-тесты на копии данных; полный `pre_update` backup (dump+snapshot+manifest) локально и offsite с проверкой (UPDATE_MANAGEMENT §3); известны точные digest'ы новых образов; записан текущий Alembic revision, исходное число строк `files` и распределение по статусам; окно обслуживания; доступ оператора/DBA.
1. **Maintenance mode + ingress global write fence:** включить `system.maintenance` в PostgreSQL (dispatch paused, uploads paused, processing paused, writes blocked, баннер UI; единый источник — settings PG, не локальный кэш) и закрыть mutating ingress на Caddy/периметре (`POST/PUT/PATCH/DELETE /api/v1/*` и `/files/tus/*` → 503 maintenance/закрыто). Не полагаться на то, что старый API уважает флаг.
2. **Остановить/заблокировать все старые file-mutating API и hooks:** остановить/масштабировать в 0 **все** старые API-инстансы и tusd (все реплики; без rolling), отключить их авто-рестарт/оркестраторный rollout на время операции, остановить обработчики upload hooks (pre-create/pre-finish/post-finish/post-terminate) и любые старые API-background задачи (Event Relay, upload-finish). Убедиться, что старые контейнеры/процессы не могут быть подняты автоматически; на периметре остаётся только maintenance-заглушка/read-only health.
3. **Пауза dispatch и остановка/дренирование workers/scanner/rescan/upload-finish:** остановить `scheduler`/Beat, затем все Worker-контейнеры/процессы всех очередей, включая `worker-maintenance` (scanner/rescan, GC, cleanup, preview/thumbnail, recovery/lease sweep, retry sweep), остановить внешние scanner/rescan/upload-finish операции; дождаться завершения in-flight в пределах таймаута (drain), при превышении — штатно terminate и очистить workdir; убедиться, что новые задачи не берутся. Остановить preview/thumbnail генерацию (API/worker) и staging cleanup; активные upload-сессии не завершать старым кодом (после fence они не могут finish). Сообщения Celery в broker могут остаться — потребителей нет; новые Worker позже обработают их под Gate.
4. **Подтвердить отсутствие in-flight writers и включить DB write fence:** проверить, что нет старых API/tusd/worker/scheduler/scanner/cleanup/preview процессов и их auto-restart; проверить `pg_stat_activity`: нет сессий `app_rw`/иных старых app-ролей с активными/открытыми транзакциями к `files`/`folders`/`upload_sessions`/`objects`/`jobs` (кроме оператора/`app_migrator`), при необходимости завершить остаточные `app_rw` сессии `pg_terminate_backend`; на уровне PostgreSQL включить дополнительный барьер: `ALTER ROLE app_rw SET default_transaction_read_only = on` (DBA/оператор; миграция идёт под `app_migrator`, которому запись нужна) и проверить новым `app_rw`-подключением `transaction_read_only=on`. Если ролевой барьер невозможен — требуется эквивалентная сетевая/процессная изоляция, доказывающая отсутствие любого старого writer; иначе миграцию не начинать. Проверить отсутствие активных transaction locks на `files`; зафиксировать момент fence/backup.
5. **Выполнить migration/backfill:** `alembic upgrade` под `app_migrator` (CLI, не auto-migrate), одна транзакция; первым шагом `LOCK TABLE files, folders IN ACCESS EXCLUSIVE MODE`, затем DDL/backfill по §19.1 (или additive 0005 с тем же backfill). `ACCESS EXCLUSIVE` удерживается до commit: конкурентный INSERT/UPDATE/DELETE (включая гипотетический пропущенный старый writer) блокируется и не может проскочить между `UPDATE ... SET scan_history_verified=false` и commit. Backfill обновляет **все** строки `files`, существующие на момент lock; `infected_at` выставляется только по `scan_status='infected'`; в той же транзакции до commit проверить: число строк `files` = зафиксированному до миграции, `count(*) WHERE scan_history_verified=true` = 0; иначе `RAISE EXCEPTION` → rollback всего migration tx, fence не снимать.
6. **Проверка после commit:** Alembic head 0004/0005; повторно `count(*) WHERE scan_history_verified=true` = 0 и число строк `files` не изменилось (fence не даёт новым writers вставить строки); число `infected_at` соответствует legacy infected; schema/checks/index/trigger валидны; таблица `files` не содержит строк, созданных после fence. Любое расхождение/появление `true` строки → **fail-safe:** fence остаётся, rollout/возобновление запрещены; расследовать, при необходимости восстановить pre_update backup/повторить backfill под свежим fence+table lock; **никогда не выставлять `scan_history_verified=true` для legacy**.
7. **Развернуть новую версию приложения:** старые API/tusd/workers/scheduler/scanner остаются остановленными и заменяются (без overlap old/new) образами с новыми digest'ами; все реплики API, tusd/hooks, scheduler, все worker-семейства, scanner/cleanup/preview/recovery; новая версия знает поля и соблюдает `infected_at`/`scan_history_verified` во всех write paths (создание File, promote/scan finalize, rescan, trash/restore/purge/cleanup, upload hooks, Gate 1/2/3; явно управляет `scan_history_verified`, не полагаясь на DEFAULT; `infected_at` monotonic). Fence (maintenance + ingress + DB `app_rw` read-only) остаётся активным; новые Worker запускаются в maintenance/readiness-only режиме — **не захватывают lease, не consume задачи, не запускают scan/upload-finish/preview-запись**; scheduler dispatch paused; upload hooks/tusd не принимают новые загрузки. `app_rw` read-only остаётся активным на время rollout и readiness (readiness проверяется read-only); снимается только на шаге 9 после полного успеха readiness и при сохранённом maintenance write fence.
8. **Readiness всех компонентов:** проверить digest/версию каждого API-инстанса, `/readyz` (PG/FS/Redis/clamd, revision head); tusd + новые upload hooks (pre-create/pre-finish/post-finish/post-terminate) готовы и отвечают новой версией, но write fence блокирует создание; scanner/ClamAV и все Worker-семейства готовы в paused/readiness-only (ping/readiness, sandbox, БД, Без взятия lease/consume); scheduler paused; проверить `pg_stat_activity` — нет старых версий/лишних сессий, `scan_history_verified=true` count = 0, число `files` не изменилось; read-only smoke. При любой ошибке, неполном rollout (хотя бы один старый API/worker/hook/scanner или ненаготовый новый инстанс) **maintenance/write fence не снимать**.
9. **Возобновление записи/обработки:** только после полного успеха шага 8: снять DB `app_rw` read-only barrier командой `ALTER ROLE app_rw RESET default_transaction_read_only` (при сохранённом maintenance fence; убедиться, что старые образы не могут быть подняты); атомарно снять maintenance write fence в PG (writes/uploads/processing/dispatch) и открыть mutating ingress Caddy; включить upload pre-create/pre-finish, scan, cleanup/preview-запись; возобновить scheduler dispatch/retry/recovery sweeps; перевести Worker из paused в consume; проверить smoke-загрузку/конвертацию новым кодом (новый файл получает контролируемую историю/`infected_at` при infected; legacy остаётся `false`), отсутствие старых writer'ов; существующие queued/validating/retrying/processing задания на legacy-входах завершатся `failed release_blocked` без чтения/outputs (это ожидаемо). При первых признаках старого writer/ошибки — немедленно вернуть maintenance/write fence и остановить consumers.

**Fail-safe при ошибке на каждом шаге:**
- Шаг 1–2 (fence/остановка старых API/hooks) не удался/неполный → не начинать миграцию; держать maintenance/ingress закрытым; либо завершить остановку, либо отменить операцию без записи. Не оставлять старый API работающим с записью.
- Шаг 3–4 (worker/scanner/drain/quiescence/DB fence) не удался/есть неизвестная сессия или auto-restart старого контейнера → aborted before migration; schema не менять; fence не снимать; старые writers не возобновлять.
- Шаг 5 (migration/backfill/invariant внутри tx) ошибка/нарушение count → полный rollback migration tx (схема/поля не применены), fence остаётся; повторить после устранения; legacy не становится `true`.
- Шаг 6 (после commit) расхождение count/`true`/появилась новая строка → rollout и resume запрещены; fence остаётся; расследование/восстановление backup/повторный backfill под свежим fence+lock; **запрещено «исправлять» выставлением `true` legacy или запуском старого writer'а**.
- Шаг 7–8 (rollout/readiness/partial) ошибка/не все компоненты новой версии → maintenance/write fence остаётся; новый/старый writers не возобновляются; остановить неполный rollout; roll-forward/исправление; старую версию с записью не запускать (она не знает permanent block и default true). При необходимости — восстановить pre_update backup, но **без снятия fence и без объявления legacy verified**; затем повторить безопасный rollout.
- Шаг 9 (после снятия fence) инцидент/подозрение на старого writer → немедленно вернуть maintenance + ingress/DB write fence, остановить consumers; проверить `scan_history_verified=true`/новые строки; при необходимости повторный fail-closed backfill (только `false`) или restore backup; никогда не сбрасывать маркеры/не считать default true доказательством.

**Rollback/abort policy:** миграция транзакционна: до commit — rollback DDL+UPDATE, старая схема сохраняется, legacy-файлы не получают `scan_history_verified=true`; fence остаётся, повторный запуск безопасен. После commit `downgrade`/restore backup **не является безопасным работоспособным состоянием**: он удаляет/теряет постоянные маркеры; выполнять только при сохранённом maintenance/write fence и последующем повторном развёртывании новой версии/повторном backfill; **запрещено** после rollback/abort выставлять `scan_history_verified=true` legacy-строкам, снимать fence под старым API или заявлять, что legacy стал verified. `DEFAULT true` не считается доказательством ни на одном шаге; новые строки с `true` допустимы только от новой версии после полного rollout и при снятом fence.

---

## 20. План подэтапов Stage 5.4

### 5.4.1 — Files read + download
- **Scope:** owner-only `GET /files`, `GET /files/{id}`, `GET/HEAD /files/{id}/download`; filters/q/sort/cursor/limit; preview_available (false при `release_blocked`); **release-гейт выдачи D-049-O3:** download/HEAD только при `status='ready' AND infected_at IS NULL AND scan_history_verified=true`, иначе ready+release_blocked → 409 `release_blocked` (legacy ready не отдаётся); Range/ETag/If-None-Match/If-Range/304/416/410; streaming; audit `file.download` (только успешные стримы); Redis download limiter (4/user Lua slots); owner-only default (cross-owner read/`owner_id` не входят в обязательный scope 5.4.1 и заблокированы до утверждения proposed `files:read:any`, D-049-O1); deployment docs check.
- **D-049-O2 не блокирует 5.4.1:** owner-only read/download собственных файлов может выполняться независимо от O2. Допуск к старту 5.4.1: принятие Stage 5.4.0 (этот документ/D-048), migration 0004 в тестовом контуре (индексы), решение владельца по deployment storage mounts и Redis limiter. Cross-owner read D-049-O1 в обязательный scope 5.4.1 не входит; **реализацию не начинать, пока Stage 5.4.0 не принят**.
- **Модули:** `backend/app/files/{schemas,service,queries,router}.py` (новые), `backend/app/core/db_locks.py` (dedicated lock engine/helper), `backend/app/main.py` (router/limiter state), `backend/app/core/config.py`/`settings_defaults.py` (rate_limit.download_concurrent=4), optional `app/audit/download_limiter.py` (or app/core/rate_limit.py).
- **Миграции:** 0004 (индексы для list; должна быть утверждена/применена в тестовом контуре; без неё функциональность возможна, но индексы обязательны).
- **Unit:** Range/If/ETag/cursor/filter/sort/HEAD/empty; limiter Lua/lease.
- **PG17 integration:** auth/IDOR/owner/status; **admin cross-owner read по умолчанию запрещён** (owner_id/foreign checks); list/filter/sort/cursor; download 200/206/304/416/410/404; **legacy ready (`scan_history_verified=false`) / any `infected_at IS NOT NULL` ready → 409 `release_blocked` для GET/HEAD (без открытия объекта/Range/304/audit/слота limiter)**, также после 0004; HEAD; audit; limiter multi-worker/Redis down/disconnect; large streaming memory; no secrets.
- **Security:** foreign 404; quarantined owner 403; **admin cross-owner read по умолчанию запрещён** (403 `owner_id != self`, 404 foreign id; capability `files:read:any` только proposed/open); API key scopes; range/headers injection; audit.
- **Acceptance:** контракт §11/§13/§14; нет whole-file RAM; audit lossless; limiter enforced (or explicit documented deferral); release-гейт legacy ready подтверждён тестом; CI green.

### 5.4.2 — Files mutations
- **Scope:** `PATCH /files/{id}`, trash/restore/DELETE purge (только ready/trashed); file locks/row guard; batch provenance for individual trash; ref_count exactly once; folder checks; unique conflicts; **restore release-гейт:** trashed+`release_blocked` → 409 `release_blocked`, файл остаётся `trashed`, без audit/outbox/изменений; purge разрешён и сохраняет `infected_at`/`scan_history_verified`; audit `file.rename/move/trash/restore/purge`; public events `file.updated/moved/trashed/restored/purged`; internal event preservation. **D-049-O2 (quarantined/staged disposal) — блокирующий открытый вопрос:** до решения владельца не реализовывать discard/DELETE для quarantined/staged и не менять их состояния.
- **Модули:** `app/files/service.py`, router/schemas; `app/storage/trash.py` refactor (session-neutral helpers, no hidden commit/separate session; allow request meta; row lock checks in service); `app/storage/locking.py`/new `db_locks.py`; `app/files/folders` helpers not yet.
- **Миграции:** 0004 (trash_batch_id columns/checks/backfill).
- **Unit:** state transitions/idempotency/conflict mapping/event payload redaction.
- **PG17 integration:** rename/move/conflicts/IDOR; trash/restore/purge/ref_count/object_id/history; repeat; concurrent trash/restore/purge; restore parent trashed/deleted; object gone; audit rollback; legacy batch isolation; **legacy trashed clean/unknown restore → 409 `release_blocked` без изменений; infected trashed restore → 409; repeat restore blocked остаётся 409; delete/restore blocked purge сохраняет маркеры; rollback не оставляет частичных изменений.**
- **Security:** foreign 404/admin 403-404; no cross-owner move; mass assignment; audit no secrets/content.
- **Concurrency:** deterministic locks/row waits; ref_count never negative/double decrement; rollback atomicity.
- **Acceptance:** §5/§6/§11.7–11.10; ref_count proof; idempotency documented; CI green; явно зафиксировано, что quarantined/staged disposal не реализован до решения D-049-O2 (блокирует полноту lifecycle/5.4.4).

### 5.4.3 — Folders CRUD + tree + cycle prevention
- **Scope:** `GET /folders` (level mode + trash mode + legacy tree=1), `POST /folders`, `GET /folders/{id}` + active/trash counters, `PATCH /folders/{id}` rename/move; cycle protection (`F` xact advisory first + recursive CTE + trigger defense); partial unique; audit/public folder events.
- **Модули:** `app/files/folders_service.py` (or service split), router/schemas; `app/core/db_locks.py`; migration 0004 trigger/partial unique/indexes/backfill.
- **Миграции:** 0004.
- **Unit:** tree/cycle/counters/search/sort/cursor/trigger SQL rules.
- **PG17 integration:** CRUD, levels, q/sort/cursor, counters exact active/trash; IDOR/admin; unique conflicts; rename/move; trigger direct SQL cycle; concurrent A↔B moves deterministic (service lock; row-lock trigger/codelocks; pg_locks proof); migration tests.
- **Security/concurrency:** no cycles/deadlock API; foreign 404; owner-only mutations.
- **Acceptance:** §8/§12; counters separate; tree levels; migration upgrade/downgrade.

### 5.4.4 — Folder cascade trash/restore/purge + upload consistency
- **Scope:** `POST /folders/{id}/trash`, `/restore`, `DELETE /folders/{id}`; batch cascade; active upload cancellation; staging cleanup policy; upload pre-create/finish phase A/B folder rechecks; upload lock migration to PG session advisory (`U`); cleanup uses `U`; fold purge tombstone; ref_count purge; events/audit; no active upload bypass. **D-049-O2 блокирует полноту folder trash/purge:** при наличии `staged/quarantined` файлов операции возвращают 409; окончательная политика их удаления/разблокировки папок требует решения владельца. **Folder restore release-гейт (D-049-O3) и точная выборка:** restorable — только папки `deleted_at IS NULL AND trashed_at IS NOT NULL AND trash_batch_id=B` (обход root/кандидатов) и файлы `status='trashed' AND deleted_at IS NULL AND trash_batch_id=B` в них; **purged `status='deleted'` и tombstone `deleted_at IS NOT NULL` с сохранённым B пропускаются**, не восстанавливаются, не получают ref_count, не меняют маркеры и не блокируют допустимые объекты; если любой **выбранный** файл `infected_at IS NOT NULL OR scan_history_verified=false` (включая legacy trashed clean/unknown), весь restore → 409 `release_blocked`, ни одна папка/файл не восстановлены, маркеры/`trashed_at`/`trash_batch_id` не изменены; tombstone не получает `trashed_at=NULL` (CHECK сохранён); purge сохраняет маркеры. D-049-O4 (active tombstone purge с tombstone-потомками) — отдельное proposed/open решение.
- **Модули:** `app/files/folders_service.py`; `app/uploads/{service,router}.py`; `app/storage/service.py` (split promote phase A/scan/finalize + guards; seal under SHA); `app/storage/upload_lock.py` → PG session advisory (or new `db_locks.py`, preserve test semantics); `app/storage/cleanup.py` (U lock); `app/storage/trash.py` batch/purge helpers; migration 0004.
- **Миграции:** 0004 (deleted_at/trash_batch_id/backfill/checks).
- **Unit/Integration:** cascade trash/restore/purge, nested batches, manual/legacy non-revival, parent checks, name conflicts atomic, **batch restore release_blocked атомарно 409 без частично восстановленных объектов/папок; blocked именно выбранный файл; purged/deleted/tombstone-потомки с тем же batch пропускаются и не блокируют допустимые; legacy trashed batch с unknown/clean блокируется целиком; все выбранные rows под FOR UPDATE; повторный restore blocked стабильно 409; tombstone CHECK сохранён; purge сохраняет маркеры**, active upload cancellation/cleanup, finish in trashed/deleted/cancelled folder 409, pre-create blocked, ref_count/history/FK; concurrent folder trash vs finish/pre-create/move, trash/restore/purge, cleanup waits, deadlock/lock graph proof; audit/outbox.
- **Security:** owner-only; no cross-owner; admin no mutations; no data resurrection/deletion beyond policy.
- **Acceptance:** §8/§9/§17; no ready file in trashed/deleted folder; **§21.4: purged file/tombstone folder с сохранённым B не восстанавливаются, CHECK не нарушается, допустимые объекты восстанавливаются, ошибка blocked/name/object → атомарный rollback**; upload pipeline tests/tus e2e regression green; deployment mount prerequisite flagged; D-049-O2/O4 статусы явно зафиксированы (quarantined/staged остаются 409, active tombstone purge — 409 по умолчанию).

### 5.4.5 — Preview/thumbnail + admin rescan
- **Scope:** `GET preview`, `GET thumbnail` с release-гейтом (`ready AND infected_at IS NULL AND scan_history_verified=true`, иначе 409 `release_blocked`); lazy versioned cache/manifest; PG `P` lock; text/WebP/CSP/nosniff/ETag/304; rescan `AdminPrincipal` only quarantined; PG `V` try-lock; finalize tx with `F/X/H/O`; `complete_promote`/`_attach_object` guards; public `file.scanned` (без `file.updated`)/internal scan events; audit `file.rescan`/`scan.blocked`; tool errors fail-closed. **D-049-O3 (постоянный блок):** `files.infected_at` выставляется при infected и никогда не сбрасывается; `files.scan_history_verified=false` (все legacy после 0004) — постоянный fail-closed блок; prior-infected/legacy-unverified rescan clean остаётся `quarantined` (report/status обновляются, attach/ref_count нет); **preview/thumbnail: ready+release_blocked → 409 `release_blocked` до генерации/кэша/304; `preview_available=false`; legacy ready protect from unsafe serving;** повторные/параллельные clean-rescan не освобождают; release требует отдельного решения владельца; D-049-O2 блокирует безопасную утилизацию остающихся quarantined файлов.
- **Модули:** `app/files/service.py`/router/schemas; `app/storage/preview.py` (generator version manifest/versioned paths/text helper); `app/storage/service.py` (rescan/finalize/complete_promote/promote refactor); `app/core/db_locks.py`; migration 0004 (columns `files.infected_at`, `files.scan_history_verified` + backfill); API_SPEC doc update.
- **Unit:** preview format/headers/version invalidation/text cap; rescan state matrix/guards/refcount; Redis? no.
- **PG17+FS:** preview PDF/image/text/unsupported/415/headers/304/concurrent `P` lock/cache hit/version bump regeneration; rescan states (quarantined clean/suspicious/infected/error, ready/trashed/deleted, missing quarantine, busy, concurrent, ClamAV required/off failure), double ref_count, purge/GC race, audit/events; real mutool/vips availability checks.
- **Security:** no active HTML/SVG; auth/status; admin-only rescan; infected not released automatically; audit.
- **Acceptance:** §15 и §21.1 (обязательные сценарии 1–7); preview cache version policy; fail-closed rescan; **infected_at/scan_history_verified — постоянный блок, clean-rescan не сбрасывает**; concurrent rescan не обходит; regression promote/upload/storage tests green; deployment rw metadata/quarantine/objects resolved or explicitly blocked; D-049-O2/O3 статус зафиксирован.

### 5.4.6 — Regression, documentation, CI, PR
- **Scope:** sync API_SPEC/DATABASE/STORAGE/SECURITY/TESTING/IMPLEMENTATION_PLAN/CHANGELOG/FRONTEND notes; migration 0004 verification; full local regression (unit, PG17 integration, ruff/format/mypy strict, coverage gates, fs/large, tus e2e/load/restarts, infra incl. gitleaks, frontend checks untouched, config-check); update CI; PR without merge; final report.
- **Acceptance:** all gates green; no code outside Stage 5.4; migration upgrade/downgrade tests; docs consistent; independent review ready.
- **Dependencies:** 5.4.1–5.4.5. **Risks:** volume/regression; deployment config decision.

**Кросс-этапное требование (Stage 6+ Job Manager/Worker и Stage 19 Batch, контракт `TASK_QUEUE.md`):** Stage 5.4 не реализует `/jobs`/`/batches`, но фиксирует единый инвариант `processing_allowed = (status='ready' AND infected_at IS NULL AND scan_history_verified=true)` и обязательные проверки при создании single/batch, Worker validation/pre-read/promote, retry/recovery/redelivery и для уже существующих заданий после миграции (§23), а также Gate 2 lease/job lock (J FOR UPDATE, `lease_expires_at > clock_timestamp()`, stale/blocked split, §23.6/§21.5) и запуск Worker в maintenance/readiness-only на время stop-the-world migration §19.3. Реализация этих проверок входит в критерии приёмки Stage 6/19; до неё legacy `ready` не должен попадать в конвертацию ни через один путь. `API_SPECIFICATION.md §4.6` и `TASK_QUEUE.md §3.1/§3.2/§14` синхронизированы с этим документом.

---

## 21. Критерии приёмки каждого подэтапа

**Общее предусловие:** Stage 5.4.0 должен быть принят (этот документ/D-048/D-049); реализация не начинается до приёмки. **D-049-O2 не блокирует 5.4.1:** owner-only read/download собственных файлов может выполняться независимо от O2 после закрытия общих предусловий: принятие 5.4.0, migration 0004 в тестовом контуре (индексы), решение по deployment storage mounts и Redis limiter. Cross-owner read D-049-O1 в обязательный scope 5.4.1 не входит; D-049-O2 блокирует только безопасное удаление quarantined/staged и связанные части folder trash/purge (5.4.2/5.4.4/5.4.5) и требует решения владельца.

- **5.4.1:** все read/download endpoint’ы соответствуют §11/§13/§14; IDOR/authz/status tests; **admin cross-owner read по умолчанию запрещён** (`owner_id != self` → 403; foreign id → 404); capability `files:read:any` не считается утверждённым; **release-гейт: legacy ready с `scan_history_verified=false`/`infected_at IS NOT NULL` → 409 `release_blocked` на download/HEAD; `preview_available=false`**; Range/ETag/If-*/416/304/206/410; streaming memory bound; audit `file.download`; Redis limiter behavior (multi-worker, Redis down) or explicitly approved deferral; OpenAPI/contract tests; CI green.
- **5.4.2:** file mutations atomic under locks; trash/restore/purge/ref_count/idempotency/conflicts/audit/outbox; no foreign mutation; rollback on failures; **restore заблокированного trashed → 409 `release_blocked`, файл остаётся trashed без частичных изменений; purge сохраняет маркеры; маркеры никогда не сбрасываются**; existing storage/upload tests green; quarantined/staged disposal **не реализован** до решения D-049-O2 (явный блокер полноты lifecycle/5.4.4).
- **5.4.3:** folder CRUD/tree/levels/search/sort/cursor/counters; cycle prevention verified under concurrent/API + direct SQL; unique/partial index; migration tests; no cycles; IDOR.
- **5.4.4:** cascade batch semantics (no manual/legacy resurrection); **folder/batch restore атомарно 409 `release_blocked` при любом blocked файле batch (никаких частичных изменений/снятия ограничений); legacy trashed unknown не восстанавливается; маркеры не сбрасываются; purge сохраняет историю**; uploads cancelled/blocked in trashed/deleted; finish/pre-create rechecks; cleanup policy; purge preserves FK/history/ref_count; deterministic concurrency tests; lock graph proof; no deadlocks; audit/outbox; **D-049-O2 blocker:** folder trash/purge с quarantined/staged возвращают 409; окончательная разблокировка/утилизация требует решения владельца; active tombstone purge semantics (D-049-O4) зафиксирована как текущее 409 + предложение.
- **5.4.5:** safe preview/thumbnail cache versioning; no raw active content; headers; **preview/thumbnail release-гейт: legacy ready/blocked → 409 `release_blocked` без генерации/кэша; `preview_available=false`**; rescan admin-only/quarantined/refcount/single attach/fail-closed; **prior-infected+clean остаётся quarantined (не ready)** до решения D-049-O3; audit/events (`file.scanned`, без `file.updated`); tool timeout error mapping; deployment prerequisites documented.
- **5.4.6:** full local + CI regression; coverage thresholds not lowered; gitleaks clean; docs updated; PR not merged.

### 21.1. D-049-O3 — обязательные сценарии приёмки (постоянный блок infected)

1. **Первичный scan `infected`:** `quarantined/pending` → `quarantined/infected`; `files.infected_at` установлен (non-NULL), `status` остаётся `quarantined`, `object_id=NULL`, `ref_count=0`; download/preview запрещены (403/409), событие `file.scanned` (`status=quarantined, scan_status=infected, release_blocked=true`), audit `file.rescan`/`scan.blocked` при block.
2. **Первый rescan `clean`:** даже при `report.ready_allowed=true` файл остаётся `quarantined` (report/scan_status обновляются на clean), `infected_at` остаётся non-NULL, attach/`ref_count+1` не выполняются, download blocked, `file.scanned` c `release_blocked=true`.
3. **Второй rescan `clean`:** файл снова остаётся `quarantined`; `infected_at` не сбрасывается; повторный clean не открывает доступ.
4. **Многократные clean-rescan (N раз, в т.ч. параллельно):** при любом числе последовательных и параллельных rescan `status` остаётся `quarantined`, `infected_at` non-NULL, `object_id=NULL`, `ref_count=0`; параллельный rescan сериализуется `NS_SCAN` try-lock (второй → 409), ни один не выполняет attach.
5. **Rescan `suspicious`/`error`:** файл остаётся `quarantined` (scan_status suspicious/error), без attach/ref_count; `infected_at` не сбрасывается (если был установлен), fail-closed.
6. **Обычный quarantined-файл, никогда не бывший infected** (`infected_at IS NULL AND scan_history_verified=true`): rescan clean/skipped → `ready` ровно один attach (`object_id` set, `ref_count+1`, `file.scanned release_blocked=false`); повторный rescan уже ready → 409. Legacy-файл с `scan_history_verified=false` (включая legacy `scan_status='clean'`/`quarantined`) ведёт себя как заблокированный (как п.2–4), не ready.
7. **Нельзя обойти запрет параллельными rescan или конкурентными операциями:** конкурентные rescan одного файла — один winner/второй 409; конкурентные trash/restore/purge/folder-trash/upload-finish не могут сбросить `infected_at`/`scan_history_verified` или выполнить attach поверх quarantined; `release_blocked` проверяется под `File FOR UPDATE` в одной tx с attach; никакой код-путь (clean rescan, trash, restore, purge, cleanup) не сбрасывает `infected_at`/`scan_history_verified`; при сбое/rollback значения не меняются; миграционный тест проверяет fail-closed для legacy.

### 21.2. D-049-O3 — обязательные сценарии legacy-миграции, restore и конкурентности (приёмка 5.4.1–5.4.5)

1. **Legacy `trashed` + `scan_status='clean'` + неизвестная история:** после 0004 `scan_history_verified=false`, `infected_at=NULL` (история не доказуется); `POST /files/{id}/restore` → 409 `release_blocked` (`reason="legacy_unverified"`), файл остаётся `trashed`, `trashed_at`/`trash_batch_id`/`updated_at` не изменены, audit/outbox нет, download/preview недоступны (409/403); НЕ переходит в `ready`.
2. **Legacy `trashed` unknown-history через folder batch restore:** папка с файлом(ами) legacy `scan_history_verified=false`; `POST /folders/{id}/restore` → 409 `release_blocked` (`blocked_files=N`), атомарно: ни одна папка/файл subtree не восстановлены, статусы/`trashed_at`/`trash_batch_id` неизменны, нет частичного снятия ограничений; файл недоступен никаким путём.
3. **Legacy `trashed` с известным infected verdict (`scan_status='infected'`):** после 0004 `infected_at` установлен (оценка), `scan_history_verified=false`; restore (файл и folder batch) → 409 `release_blocked` с приоритетом `reason="ever_infected"`; `infected_at` остаётся non-NULL; purge допустим, но маркер сохраняется; deleted невосстановим (410).
4. **Legacy `ready` с неизвестной историей:** после 0004 `scan_history_verified=false`, metadata/list владельцу доступны, но `preview_available=false`; `GET/HEAD download`, `preview`, `thumbnail` → 409 `release_blocked` до открытия объекта/стрима/Range/304/генерации/кэша/audit/limiter; никакой запрос не делает файл доступным; повторная загрузка того же контента = новый файл (новая история).
5. **Legacy `deleted`:** restore → 410 `gone`; download/preview недоступны; `infected_at` (если был) и `scan_history_verified=false` сохраняются, purge/cleanup/повторные операции их не сбрасывают; исторические маркеры не очищаются.
6. **Конкурентность restore/rescan/trash/upload-finish:** restore и rescan/trash/purge над одним файлом сериализуются `F` xact + `File FOR UPDATE` (folders/files ordered); конкурентный rescan, выставляющий `infected_at`, и restore не могут привести к `ready`/выдаче заблокированного файла; clean-rescan не снимает блок; после commit любого порядка `release_blocked` не обходится; rollback не оставляет частичного состояния; блокировки release-гейта в той же tx, что переход/download-решение.
7. **Ошибка batch restore:** ошибка любого файла batch (release_blocked, object missing, name_conflict, ошибка/rollback tx) → ни один объект/папка не восстановлены, нет частично восстановленных файлов и частично снятых ограничений, маркеры неизменны; повтор после устранения причины — атомарно успешен (для незаблокированного batch) либо снова 409 `release_blocked`.
8. **Новые файлы после миграции:** новый `staged` имеет `scan_history_verified=true`; пройдя scan/promote, файл может стать `ready` только если `infected_at IS NULL AND scan_history_verified=true`; любой infected когда-либо → `infected_at` non-NULL навсегда, rescan clean не переводит в ready; `scan_history_verified=false` новым файлам не выставляется, кроме явного legacy/будущего механизма.
9. **Дополнительно — legacy `staged`/`quarantined`:** после 0004 `scan_history_verified=false`; quarantined clean-rescan остаётся `quarantined` (blocked), attach/ref_count нет; staged/quarantined недоступны для download/preview; disposal — вне scope до D-049-O2.
10. **Дополнительно — идемпотентность и повторный restore:** повторный restore заблокированного trashed всегда 409 `release_blocked` (no-op); restore уже ready (незаблокированного) → 200 no-op; restore deleted → 410; `infected_at`/`scan_history_verified` не меняются ни при 200, ни при 409/410/500.
11. **Дополнительно — preview race:** если файл стал `trashed`/`deleted`/`release_blocked` во время генерации preview, публикация/отдача не происходит; возвращается 409/410/403; кэш заблокированного файла не публикуется.
12. **Дополнительно — migration invariant:** после upgrade 0004 на legacy-данных количество строк с `scan_history_verified=true` равно 0; все legacy статусы (staged/quarantined/ready/trashed/deleted) с `scan_status='infected'` имеют non-NULL `infected_at`; повторный upgrade/downgrade-тест не теряет маркеры при backup/restore (downgrade снимает поля — только с бэкапом).

### 21.3. Job Manager/Worker — обязательные сценарии приёмки processing gate (D-048/D-049-O3; Stage 6+/19)

1. **Legacy `ready` + `scan_history_verified=false` в `POST /jobs`:** запрос с таким `input_file_ids` → **409 `release_blocked`** (`details` содержит `file_id`, `reason="legacy_unverified"`/`ever_infected`, при необходимости item); ни job, ни `job_inputs`, ни outbox, ни idempotency-записи не создано; содержимое не читалось; `infected_at`/`scan_history_verified` не изменены; clean rescan до/после не разрешает.
2. **`POST /batches` поэлементно:** каждый элемент и каждый `input_file_ids` проверяется; blocked в любом элементе/любом файле (включая дубли) → **409 `release_blocked`** с `details.items[{index,file_id,reason}]`; **ни parent, ни один child, ни `job_inputs`, ни outbox** не созданы (полный rollback); ошибка/исключение середины batch — то же; частично созданных заданий нет. Валидный batch при последующей блокировке файла: affected child fails, другие по `on_error`, blocked child outputs отсутствуют.
3. **Уже существующее `queued`-задание после миграции:** job создан до 0004 / до блокировки; после 0004 Worker захватывает `queued→validating`, Gate 1 видит `scan_history_verified=false` → `validating→failed` с `error.code="release_blocked"`, `retryable=false`; объект не открывался, workdir без входного содержимого, outputs/`job_outputs`/ref_count не созданы; событие `job.failed`/`job.status_changed`, `job.succeeded` нет. То же для `validating`, `retrying`, автоматического retry и `processing`, не успевшего прочитать вход (Gate 2) или опубликовать (Gate 3).
4. **Worker перепроверяет непосредственно перед чтением:** задание создано при `processing_allowed=true`, затем файл стал `trashed`/`deleted` или `infected_at` выставлен/`scan_history_verified=false` до запуска Worker / между `validating` и чтением; Gate 1/2 под свежими locks `J(jobs FOR UPDATE) → F xact → files FOR SHARE` (и `H/O` для Gate 2) читают актуальные поля/lease_token/`lease_expires_at > clock_timestamp()` и отказывают до открытия объекта; при действующем lease `failed` `release_blocked` (Case A); stale/expired lease → no-op без изменений job/attempts/events (Case B); никакого результата/кэша/workdir-входа. Прямой обход (`open(objects/<sha>)` или чтение quarantine из Worker/плагина) запрещён тестом/контрактом; Storage Manager выдаёт вход только через guarded job-input gate (open fd/hardlink под locks, copy после release).
5. **Ручной retry (`POST /jobs/{id}/retry`):** для `failed/cancelled` с blocked входом → **409 `release_blocked`**, статус не меняется, attempts/outbox/audit-перехода нет; для `failed` с `error.code=release_blocked` retry также 409; для незаблокированного входа → `queued` (attempts не сбрасывается), но следующий Worker attempt снова проходит Gate 1/2/3; ретрай не обходит блок.
6. **Recovery, lease sweep и повторная доставка Celery:** истёкший lease → `retrying`/`failed` по `worker_lost`; следующий attempt проходит Gate заново; дубль сообщения Celery атомарно проигрывает захват (`WHERE status='queued'`) или no-op для failed/succeeded; зомби с истёкшим `lease_token` не может пройти Gate 2/3 или promote; ни recovery, ни redelivery не читают blocked-вход и не создают outputs.
7. **Изменение состояния между созданием и Worker:** файл `ready` → `trashed`/`quarantined`/`deleted`/object missing/sha mismatch/owner не совпал/размер-формат не ok; Worker safely fails (`release_blocked` для скана/блока, `validation`/`gone` для object) без чтения содержимого и без outputs. Если файл стал non-processing_allowed **во время** обработки после Gate 2 (например, trash): Gate 3 перед promote отменяет публикацию — outputs/файлы результата/`job_outputs`/ref_count не созданы, workdir очищен, задача `failed` `release_blocked` (`retryable=false`), содержимое не публикуется. Если успел пройти Gate 3 и promote, а файл заблокирован после — результат уже создан до изменения; повторный запуск/retry не допускается.
8. **Конкурентные гонки:** детерминированные тесты гонок `POST /jobs`/`POST /batches` vs trash/restore/rescan/purge/upload-finish; job-scoped tx берут `J(jobs FOR UPDATE, ordered job_id)` первым, затем `F` xact (owner, sorted) + `files` row locks ordered by file_id; job-only операции (heartbeat/recovery/cancel) — J only; если trash/block закоммичен раньше — creation/Worker видит отказ и не читает; если creation/Gate 2 раньше — последующая блокировка сериализуется, а Gate 3 не даёт опубликовать результат; ни в одном расписании Worker не начинает обработку blocked-файла; deadlock-free lock order `J→F→S→R→X→Q→H→O→G` (не-job: `F→S→R→X→Q→H→O→G`); rollback не оставляет job/job_inputs/outputs/ref_count.
9. **Атомарность `jobs` + `job_inputs`:** `INSERT jobs` и `INSERT job_inputs` (и outbox) только в одной транзакции Job Manager после проверки всех входов; сбой на любом шаге/ошибка проверки → нет ни job, ни job_inputs, ни outbox; нет API/иного пути добавить/изменить `job_inputs` в обход gate; `job_inputs` неизменяемы после создания; повтор с Idempotency-Key возвращает существующий job (200) и не создаёт дубль/не обходит Worker gate.
10. **Новые файлы после миграции:** новый `ready` с `infected_at IS NULL AND scan_history_verified=true` проходит processing gate (если owner/object правки/admission ok); infected когда-либо (`infected_at` non-null) или `scan_history_verified=false` — никогда; clean rescan не снимает; legacy можно обработать только как новый файл после повторной загрузки (новая история).
11. **Маркеры:** ни creation, ни Worker, ни retry/retry-recovery, ни trash/restore/purge/cleanup не сбрасывают `infected_at`/`scan_history_verified=false`; проверка/отказ не меняет файл; clean rescan остаётся blocked.
12. **Миграция 0004/0005:** применяется только stop-the-world процедура §19.3 (maintenance+ingress+DB write fence, остановка всех старых API/tusd/hooks/workers/scanner/recovery/preview, quiescence, `LOCK TABLE files, folders IN ACCESS EXCLUSIVE`, backfill `false`, `true=0`/count, rollout новой версии paused/readiness-only, readiness, resume); тест с существующими `queued/validating/retrying/processing` job-записями на legacy-входах: после миграции ни один не публикует outputs и все при следующем gate → `failed release_blocked`; in-flight zombie не может promote; outputs, созданные до миграции, не пересчитываются/не удаляются миграцией.

### 21.4. Folder batch restore — обязательные сценарии выбора объектов (D-048/D-049-O3)

1. **Purged file с сохранённым `trash_batch_id`:** `files.status='deleted'`, `trashed_at IS NOT NULL`, `trash_batch_id=B`, `deleted_at IS NOT NULL`, маркеры сохранены; `POST /folders/{root}/restore` его **не выбирает**: файл остаётся `deleted`, не получает `ready`/`object_id`/`ref_count`, `trashed_at`/`trash_batch_id`/`deleted_at`/`infected_at`/`scan_history_verified` не меняются; restored-события нет; остальные допустимые объекты B восстанавливаются согласно политике. Если допустимых детей нет — восстанавливается только сам root.
2. **Tombstone folder (`deleted_at IS NOT NULL`) с сохранённым B:** если это root → **410 `gone`**, ничего не восстановлено; если потомок → пропускается, не переводится в active, `deleted_at`/`trashed_at`/`trash_batch_id` сохраняются, его потомки не выбираются; CHECK `deleted_at IS NULL OR trashed_at IS NOT NULL` остаётся валиден (tombstone никогда не получает `trashed_at=NULL`).
3. **Restorable trashed file/folder с B:** выбран, переводится `status='ready'` / `trashed_at=NULL, trash_batch_id=NULL`, `deleted_at` остаётся NULL; `object_id`/`ref_count` не меняются; `infected_at`/`scan_history_verified` не меняются; parents и path после restore active.
4. **Другой batch / ранее вручную удалённые / вложенные batch:** не выбираются и не меняются; остаются trashed/deleted; их отдельный restore проходит свои фильтры/release-гейт и требует active parent.
5. **Blocked legacy-файл среди выбранных (`status='trashed'`, B, `scan_history_verified=false`/`infected_at`):** **409 `release_blocked`** (`blocked_files=N`), атомарный rollback: ни один выбранный файл/папка не восстановлены, никаких частичных изменений/снятых ограничений; **purged/deleted blocked-файл с тем же B не выбирается и не вызывает 409**; blocked-маркеры сохраняются.
6. **Конфликт имён:** выбранный файл/папка конфликтует с active/ready namespace или с другим выбранным → **409 `name_conflict`**, атомарный rollback. Имена purged `deleted`/tombstone не резервируются (partial unique `WHERE trashed_at IS NULL AND deleted_at IS NULL`) и конфликта не создают.
7. **Отсутствующий объект хранения:** выбранный trashed-файл с `object_id IS NULL` или отсутствующим файлом в objects → **410 `gone`**, атомарный rollback; purged/deleted-файлы (не выбранные) не проверяются на object existence.
8. **Ошибка/rollback batch restore:** любая из ошибок (release_blocked/name_conflict/gone/исключение tx) не оставляет частично восстановленных объектов/папок и частично снятых ограничений; все выбранные rows под `FOR UPDATE` до проверок; повтор после устранения причины атомарен; статус/маркеры включённых purged/deleted не меняются.
9. **CHECK tombstone:** после restore выбрать `folders` с `deleted_at IS NOT NULL` невозможно получить `trashed_at IS NULL`; tombstone никогда не обновляется restore; direct-SQL тест/проверка constraint.
10. **Конкурентный purge vs restore:** при гонке `DELETE /files/{id}` (trashed→deleted) и `POST /folders/{id}/restore` сериализация `F` xact + row locks: если purge закоммичен до взятия lock restore, файл становится deleted и исключается (skip), не блокируя остальные; если restore раньше — файл стал ready, purge получает 409/не находит trashed; ни в одном порядке deleted-объект не становится active, partial restore нет.
11. **Повторный restore:** active root после успешного restore → 200 no-op (включая если в поддереве остались purged/tombstone); повторный restore после 409 blocked остаётся 409; deleted root → 410; маркеры не меняются.


### 21.5. Gate 2 — обязательные сценарии приёмки lease/job lock (Stage 6+)

1. **Lease истёк до Gate 2 (recovery ещё не обновил строку):** `lease_expires_at <= clock_timestamp()`; Worker берёт `J FOR UPDATE`, видит истечение, объект **не открывается**, fd/hardlink не создаются; job/attempts/events/outbox не меняются; только собственный workdir очищается; stale no-op.
2. **Recovery первым заблокировал/обновил job row:** Recovery держит `J`/меняет lease/status; старый Worker ждёт `J FOR UPDATE`, после commit видит новый `lease_token`/status/истёкший lease → Case B, объект не открывает, job не меняет; новый Worker с новым lease успешно проходит Gate 2 (сценарий 5).
3. **Gate 2 первым получил job lock — Recovery ждёт:** Worker держит `J`/F/X/H/O; Recovery/lease sweep пытается обновить/заблокировать job и ждёт на `J` (проверено `pg_locks`/таймаутом); Worker открывает fd/hardlink **только если** `lease_expires_at > clock_timestamp()` на момент проверки под J; locks удерживаются до open/hardlink, не до копирования; после commit Recovery получает J и обрабатывает истёкший lease.
4. **После смены lease старый Worker не может перевести job в failed:** Recovery/новый attempt сменил lease_token/status; старый Worker (Gate 2 или Gate 3) видит несовпадение → Case B, не меняет `jobs.status/error/attempts/finished_at`, не пишет `job.failed`/outbox/audit, не закрывает новый `job_attempts`; только локальная очистка/no-op.
5. **Новый Worker с новым lease продолжает:** новый attempt с актуальным token проходит Gate 1/2/3, открывает объект под valid lease, публикует outputs при успехе; старый Worker не мешает и не перезаписывает результат.
6. **Два Worker с разными lease_token не могут одновременно пройти Gate 2:** оба стартуют `J FOR UPDATE`; один проверяет/открывает/коммитит, второй после получения J видит несовпадение token/status → Case B; одновременного open нет; ровно один владелец lease открывает содержимое.
7. **Stale Worker не создаёт outputs/outbox/events и не меняет attempts/status:** для Case B (Gate 1/2/3) проверить нулевые изменения `jobs`, `job_attempts`, `job_outputs`, `files` outputs, `events`, `audit_log`; никаких `job.status_changed`/`job.failed`; ack/no-op; только свой workdir/fd cleanup.
8. **Действующий Worker с blocked-файлом завершает job `failed release_blocked`:** lease валиден, `processing_allowed=false` (legacy ready/`scan_history_verified=false`/`infected_at NOT NULL`) → Gate 1 `validating→failed` или Gate 2/3 `processing→failed` в одной tx с `jobs.error.code='release_blocked'`, `retryable=false`, `job.status_changed`/`job.failed`/outbox/audit; объект не открыт/ранее открытый workdir очищен; outputs/files/`job_outputs`/ref_count/`job.succeeded` отсутствуют; `attempts`/`finished_at` обновляются по обычной модели Case A; автоматического retry нет.
9. **Все locks освобождаются при rollback и ошибках open:** ошибка open/hardlink (ENOENT/ошибка ФС/исключение) или DB rollback → J/F/X/H/O/G освобождены (проверка `pg_locks`), транзакция завершена, все открытые fd закрыты, частичные hardlink/workdir удалены; поверх blocked/error не остаётся незавершённых изменений job/файлов; при действующем lease job корректно failed без outputs; при stale — no-op.
10. **Большой файл не удерживает DB locks на всё время копирования:** после open/hardlink (под locks) Worker коммитит/освобождает locks, затем медленно копирует/читает большой файл в workdir; в это время другая транзакция может залочить/изменить `jobs`/`files` (нет долгой блокировки); если параллельно trash/blocked меняет файл, Gate 3 отменяет публикацию без outputs. Удаление `objects/<path>`/GC после release не ломает чтение из открытого fd/hardlink (inode удерживается), но результат не публикуется при non-processing_allowed.
11. **Heartbeat не оживляет истёкший lease:** heartbeat после `lease_expires_at < clock_timestamp()` не продлевает/не меняет token; Worker прекращает шаги; Gate 2 после этого не открывает объект; Recovery/новый Worker обрабатывает `worker_lost`; истёкший lease с ожидающим Gate 2 не продлевается.
12. **Gate 3 split:** stale на Gate 3 (token сменён/lease истёк/status не processing) → rollback без outputs/events/изменений job; valid lease + вход стал blocked во время обработки → `processing→failed release_blocked` с событиями в tx, outputs/files/`job_outputs`/ref_count не созданы, workdir очищен.
13. **Deadlock-free с cancel/retry/recovery/heartbeat/Gate 1/Gate 3:** детерминированные тесты гонок этих операций с Gate 2; все job-scoped берут `J` первым (multi-job sorted job_id); никто не держит F/X при ожидании J; порядок `J→F→S→R→X→Q→H→O→G` подтверждён; нет deadlock/SQLSTATE 40P01, нет зависших lock'ов.

### 21.6. Безопасное применение migration 0004/0005 — обязательные сценарии приёмки (§19.3)

1. **Старый API после fence не пишет:** при активном maintenance/write fence и остановленных старых инстансах попытка старого API выполнить upload pre-create/pre-finish/finish/создать `files`/изменить `scan_status` → соединение/роль read-only/сервис остановлен отказ; в БД нет новых/изменённых строк; auto-restart старого контейнера не даёт записи (DB `app_rw` read-only fence).
2. **Все реплики/компоненты:** тест с несколькими API-инстансами, tusd, hooks (pre-create/pre-finish/post-finish/post-terminate), scheduler/Beat, worker-семействами (включая maintenance/scanner/GC/cleanup/preview/recovery), Event Relay и CLI: процедура проверяет/останавливает все; наличие любого пропущенного старого writer/сессии в `pg_stat_activity` → quiescence check fail, миграция не запускается, fence не снимается.
3. **Старый scanner/rescan/Worker:** смоделированный старый scan/rescan (infected без `infected_at`; clean→ready; upload finish; worker promote; lease sweep) после fence не может писать/менять `files`/`jobs`; при попытке в старом контейнере — отказ/останов; legacy не становится доступным/verified.
4. **Upload hooks/tusd:** pre-create/pre-finish/post-finish/post-terminate старого tusd/API не создают `files`, не переводят upload_session в finished, не запускают promote; новые upload не принимаются; активные сессии не завершаются старым кодом.
5. **Конкурентный INSERT во время backfill:** поток/сессия, пытающаяся `INSERT INTO files` (старый writer или прямой SQL) во время migration tx, блокируется `LOCK TABLE files, folders IN ACCESS EXCLUSIVE MODE`; после commit backfill все строки, существовавшие до lock/внутри tx, имеют `scan_history_verified=false`, ни одна не проскочила с `true`; invariant count `scan_history_verified=true = 0`; при попытке INSERT после commit/до rollout — `app_rw` read-only/сервис остановлен → отказ; ни одной строки с `true` нет.
6. **Count/invariant внутри tx:** если после backfill `count(*) WHERE scan_history_verified=true` > 0 или число строк `files` не совпало с pre-migration — migration tx падает/rollback; схема/поля не применены; fence остаётся; legacy не verified; повторный запуск безопасен.
7. **Post-commit verification failure:** смоделированная rogue-строка с `scan_history_verified=true`/увеличение count после commit до rollout → шаг 6 обнаружения обязателен; rollout/resume запрещены, fence остаётся; коррекция только повторным backfill в `false` под fresh fence+lock/restore backup; **никогда** не выставлять `true` и не снимать fence.
8. **DEFAULT true не доказательство:** INSERT строки с omitted `scan_history_verified` (симулированный старый/ошибочный writer) при активном fence отвергается; после rollout новая версия явно управляет полем; проверка до rollout ловит любую `true`-строку; тест не считает `DEFAULT true` гарантией истории.
9. **Partial rollout / readiness failure:** один API-инстанс/worker/scanner/hook остался старой версии или новый не ready → maintenance/write fence не снимается, writes/uploads/dispatch/processing остаются заблокированы; старый процесс не запускается для записи; fence остаётся при любом исходе.
10. **Rollout и resume только после полного успеха:** все API (digest/version/`/readyz`), tusd/новые hooks, scanner/ClamAV, все worker-семейства (paused/readiness-only без lease/consume), scheduler; `scan_history_verified=true` count=0 до resume; затем снимается fence, новые uploads/convert создают контролируемую историю, legacy остаётся false; старые queued jobs падают Gate 1 `release_blocked` без чтения/outputs; старых writer'ов/sessions нет.
11. **Rollback/abort policy:** ошибка на любом шаге → fence остаётся; rollback migration tx до commit не оставляет полей/backfill; после commit downgrade/restore backup не выставляет legacy `true` и не запускает старый API с записью; повторный безопасный rollout возможен; ни один путь не объявляет legacy verified.
12. **Worker pause/readiness:** новые Worker в maintenance/readiness-only отвечают readiness, но не берут lease/не consume/не пишут; после снятия fence начинают consume; попытка старого Worker обработать legacy после resume невозможна (Gate 1/2/3 `failed release_blocked`, без outputs).

---

## 22. Риски, ограничения и открытые вопросы

1. **Deployment storage access:** default compose API mounts `objects/quarantine/trash/metadata:ro` (`compose.yml:108-112`), противоречит `STORAGE.md §1` и блокирует promote/preview/rescan/upload locks. Нужно решение владельца: обновить compose-доступы API (objects rw для promote/complete_promote, quarantine rw, trash rw, metadata rw) или перенести запись в Worker этапа 6+. До этого production-приёмка 5.4.5/upload невозможна; test/dev профили rw.
2. **Dedicated lock connections:** session advisory locks для upload finish/cleanup, rescan, preview требуют отдельных PostgreSQL-соединений (NullPool lock engine); при большом числе параллельных длительных операций — расход PG connections; нужен лимит/мониторинг и отдельный engine (не основной pool 5+5).
3. **Trigger/MVCC:** DB trigger не является единственной гарантией циклов; API гарантирует `F` advisory lock до чтения дерева; прямые SQL-мутации могут получать deadlock/abort; при необходимости DB-wide протокол для внешних writers — документировать/хранимые процедуры.
4. **Legacy backfill (B):** восстанавливаемые legacy объекты по одному (папка не тянет потомков); UX-изменение для старых корзин; подтвердить.
5. **Промоут/сканирование refactor:** phase A/B split + guard + SHA lock before seal затрагивает stage 4 upload pipeline; высокий риск регрессии, нужен полный регресс uploads/tus/storage; `complete_promote`/`_finalize_blocked` меняют commit-семантику.
6. **Rescan infected→clean и legacy (D-049-O3, proposed/open):** автоматический release отсутствует; `files.infected_at` — постоянный неизменяемый признак (выставляется при infected, никогда не сбрасывается), `files.scan_history_verified=false` — постоянный fail-closed блок **для ВСЕХ legacy-строк после 0004** (`staged/quarantined/ready/trashed/deleted`; `scan_status='clean'` не доказывает отсутствие прошлого infected). До решения владельца любой rescan (включая многократный/параллельный clean) ранее infected/legacy-unverified файла **не переводит** в ready (остаётся `quarantined`, обновляются report/scan_status; attach/ref_count не выполняются); legacy `ready` не отдаётся (download/HEAD/preview/thumbnail → 409 `release_blocked`, `preview_available=false`); legacy `trashed` не восстанавливается (файл/folder batch → 409 `release_blocked`, остаётся trashed); legacy `deleted` невосстановим (410), маркеры сохраняются. Migration 0004 backfill не доказывает отсутствие прошлого infected и работает fail-closed; переход в ready в будущем — только по отдельному ADR/утверждению владельца.
7. **Preview tools/DoS:** synchronous mutool/vips до 120с в API threadpool может исчерпать потоки при всплеске; metadata rw mount нужен; blocking preview lock может ждать; большие входы ограничены 512 MiB; будущая фоновая генерация Worker этапа 6+ желательна.
8. **Redis limiter:** fail-open при недоступности Redis (по SECURITY §9 эфемерные лимиты сбрасываются) — риск превышения 4 стримов при аварии Redis; если владелец требует fail-closed/отложить — отдельное решение. Настройка `rate_limit.download_concurrent` новая.
9. **Tree=1 vs уровни:** API_SPEC §4.4 содержит `tree=1`, утверждено «дерево загружается по уровням»; в спецификации `tree=1` оставлен как совместимый полный снимок, основной режим — `parent_id` уровни; если требуется полностью убрать `tree=1`, это изменение контракта требует отдельного согласования.
10. **События:** фактически в коде есть внутренние технические `file.scan`, `file.ready`, `file.quarantined`, `file.scan_failed` и публичные `file.trashed/restored/purged`; `file.created/updated/moved/scanned` и `folder.*` в текущем коде отсутствуют и будут добавлены в 5.4. Публичная таксономия = утверждённый список; `file.purged` — имя purge-события (`file.deleted` не используется); `file.created` — public (не internal); `file.updated` не эмитится для scan/rescan; существующие события не переименовываются молча. **Схема `events` (`backend/app/events/models.py:12-50`) не содержит поля категории/видимости/канала**; allowlist имён — неформальное соглашение, а не реализованный механизм; явная классификация internal/public (типизированный `event_class`/`visibility` с миграцией этапа 7 или отдельный internal-поток/таблица) — обязательное проектное решение этапа 7, не выдавать за реализованное.
11. **Counters:** recursive counters не вводятся (по требованию не делать O(subtree)); если UI этапа 18 понадобятся итоги — отдельное решение/материализация.
12. **Folder tombstone retention:** физическая очистка отложена; tombstones/files deleted/FK history могут накапливаться; будущая retention/backup задача.
13. **Temporary `qwen-code-export-*.md`:** в рабочем каталоге был замечен untracked файл экспорта Qwen Code; не относится к проекту и не должен попадать в коммит (в текущем PR не включать).
14. **Processing gate вне Files API (Stage 6+/19):** запрет download/preview/thumbnail не защищает Worker; если `POST /jobs`/`POST /batches`/`job_inputs`/Worker/retry/recovery/Celery redelivery не проверяют `processing_allowed`, legacy `ready` или `infected` файл может попасть в обработку. Требуемые проверки и acceptance (§23, §21.3) обязательны для приёмки Stage 6/19; до их реализации legacy `ready` нельзя передавать в конвертацию. Риск частичного/устаревшего кэша `job_inputs` закрывается повторным чтением файла под locks Worker'ом, а не снимком на момент создания.
15. **Stop-the-world migration 0004/0005 (D-048/D-049-O3):** обычный rolling deploy/обновление при активных старых API/tusd hooks/workers/scanner/cleanup/preview/recovery недопустимо: старый writer создаст `scan_history_verified=true` по DEFAULT или изменит scan_status без `infected_at` после backfill. Требуется §19.3 (maintenance/ingress/DB write fence → остановка всех старых writers → quiescence → migration под `LOCK TABLE files, folders IN ACCESS EXCLUSIVE` + count invariant → проверка → rollout новой версии в paused readiness → readiness → resume) и acceptance §21.6. `DEFAULT true` сам по себе не гарантирует историю; частичный rollout/failure → fence не снимается, старая версия с записью не запускается; downtime окна обязателен.

### 22.1. Открытые вопросы D-049 (proposed/open; НЕ утверждены владельцем)

**D-049-O1 — cross-owner read capability `files:read:any` (предложение).** До утверждения: admin не читает/скачивает/preview/thumbnail чужие файлы и не использует `owner_id != self`; role admin и `admin:*` не дают capability. Варианты выдачи: API key explicit scope `files:read:any` (не выводится из `admin:*`, предлагается только admin-role ключам) + для JWT отдельный capability-механизм (additive claim/настройка, не в D-045) — требует отдельного ADR/утверждения. Покрывает только read/download/preview/thumbnail/list owner_id; mutations не покрывает. Блокирует включение cross-owner чтения (не блокирует owner-only 5.4.1).

**D-049-O2 — безопасное удаление/отбрасывание `quarantined`/`staged` файлов (proposed/open, БЛОКИРУЕТ часть 5.4.2/5.4.4/5.4.5; НЕ блокирует 5.4.1).** Проблема: trash разрешён только `ready`, purge только `trashed`, folder trash/purge блокируются при `staged/quarantined`, infected после rescan остаётся `quarantined`; владелец не может безопасно убрать такой файл, и он навсегда блокирует папку. Варианты (окончательный выбор — только после подтверждения владельца; скачивание quarantined и перевод в ready для обхода запрещены):

| Вариант | Права | HTTP | Состояние File после | object_id/ref_count | quarantine/staging cleanup | Audit/Outbox | Конкурентность |
|---|---|---|---|---|---|---|---|
| **A. Owner-only `POST /files/{id}/discard`** (новый endpoint, требует расширения API_SPEC) | `FilesWritePrincipal`, owner-only; admin foreign → 404 | 204 (idempotent для уже deleted; 404 foreign); quarantined/staged → discard; ready/trashed → 409 `conflict`; deleted → 204 | `status='deleted'`, `deleted_at=now`, `trashed_at` не меняется (NULL), `trash_batch_id` NULL; история (name/folder_id/sha256/size/mime_type/origin_job_id) сохраняется | `object_id` уже NULL у quarantined/staged; `ref_count` не меняется (0); декремент не требуется | под `F`/`File FOR UPDATE` + SHA advisory (если quarantined source): удалить `quarantine/<sha>` только если нет других `files` с тем же sha в `quarantined` и нет активного handoff/promote/rescan; иначе оставить shared quarantine до последнего ref; staging-остатки — существующий cleanup/terminate (не удалять файлы tusd напрямую) | audit `file.discard` (новое действие) с reason `quarantined/staged`; публичное событие `file.purged` (payload `{reason:"discarded",...}`; `file.deleted` не вводится) — выбор события требует утверждения; без содержимого | `F xact → File FOR UPDATE → SHA advisory (quarantine unlink)`; rescan сериализуется через `NS_SCAN` (try-lock busy → 409/wait) и File row; upload finish/active session: проверить связанную `upload_session`/U lock, не отбрасывать во время активного promote; cleanup не трогает row под lock |
| **B. Расширить `DELETE /files/{id}`** на `quarantined/staged` (без нового endpoint) | `FilesWritePrincipal`, owner-only; admin foreign 404 | 204; `trashed` — текущий purge; `quarantined/staged` — логический discard по тем же правилам; `ready` → 409 `conflict`; deleted → 204 idempotent; unknown/foreign → 404 | как A: `status='deleted'`, `deleted_at=now`, history preserved | как A | как A | audit `file.purge` (payload `{reason:"quarantine_discard"}`) / public `file.purged`; без нового audit action/события | как A; меняет семантику существующего DELETE (требует правки API_SPEC/тестов) |
| **C. Отдельная административная операция** (например, `POST /files/{id}/discard` админом или admin purge) | `AdminPrincipal` (отдельная административная политика; не `files:read:any`); владелец сам не может удалить quarantine-файл | 204; 404/409/410 аналогично; требует решения по scope/аудиту | как A | как A | как A | audit `file.discard` (actor admin), событие `file.purged`; все admin-действия аудируются | как A + admin-проверка; проблема UX/приватности: пользователь зависит от администратора для очистки своего quarantined файла |

**Границы блокировки:** D-049-O2 блокирует реализацию безопасного удаления quarantined/staged и связанные части folder trash/purge (5.4.2/5.4.4/5.4.5); **он не блокирует 5.4.1** — owner-only read/download собственных файлов может идти независимо после принятия Stage 5.4.0, migration 0004 в тестовом контуре и решения по deployment storage mounts/Redis limiter. Cross-owner read D-049-O1 в обязательный scope 5.4.1 не входит.

**D-049-O3 — infected rescan clean release и legacy fail-closed (proposed/open):** **постоянный признак `files.infected_at`** (timestamptz NULL) выставляется при любом вердикте `infected` (в т.ч. первичном scan и rescan) и **никогда не сбрасывается** clean-результатом/purge/cleanup; дополнительно `files.scan_history_verified` (boolean NOT NULL DEFAULT true) = **false для ВСЕХ legacy-строк** (`staged`, `quarantined`, `ready`, `trashed`, `deleted`) после backfill migration 0004 — доказать отсутствие прошлого infected нельзя, `scan_status='clean'` не является доказательством; `true` получают только строки, созданные новой версией после полного fence/rollout под новым инвариантом; `DEFAULT true` сам по себе не является доказательством истории (§19.3). Инвариант `release_allowed = (infected_at IS NULL AND scan_history_verified=true)`: если `release_blocked = (infected_at IS NOT NULL OR scan_history_verified=false)`, файл не может перейти в `ready` в результате последующих rescan, restore или быть выданным: rescan clean обновляет только report/scan_status (quarantined, attach/ref нет); restore файла/folder batch → 409 `release_blocked` без изменений, batch атомарен; download/HEAD/preview/thumbnail для ready → 409 `release_blocked` до чтения/генерации/кэша, `preview_available=false`; **конвертация:** `processing_allowed = (status='ready' AND release_allowed)`; blocked входы отклоняются `POST /jobs`/`POST /batches` (409 `release_blocked`), Worker'ом до чтения и перед promote, retry/recovery/redelivery (job → `failed` `release_blocked`, без outputs); legacy deleted → 410 и маркеры сохраняются; folder batch restore выбирает только restorable `status='trashed'`/`deleted_at IS NULL`, purged/deleted/tombstone-потомки с тем же batch пропускаются (не active/ready, маркеры/ref_count не меняются, допустимые не блокируют) (§6.2, §12.7, §21.3, §21.4). Повторные/параллельные clean-rescan/restore не обходят запрет (§21.1, §21.2). Вариант «разрешить explicit admin rescan+clean→ready» требует отдельного ADR/аудита/уведомлений и до утверждения запрещён. **Миграция:** поля добавляются в migration 0004 (или отдельная 0005, если 0004 уже применена) и требуют отдельного согласования владельцем; backfill не доказывает отсутствие прошлого infected для legacy и работает fail-closed (см. §4.2, §19.1); **применение — только по stop-the-world процедуре §19.3** (глобальный write fence, остановка всех старых writers, `LOCK TABLE files, folders`, контроль `scan_history_verified=true = 0`, rollout новой версии, затем resume); `DEFAULT true` не является доказательством истории.

**D-049-O5 — безопасный возврат доступа к legacy `ready`/`trashed` (proposed/open):** политика O3 делает все legacy-объекты fail-closed (`scan_history_verified=false`): legacy `ready` не выдаётся и не обрабатывается (`processing_allowed=false`), legacy `trashed` не восстанавливается (включая `scan_status='clean'`). Штатный безопасный путь — повторная загрузка контента как нового файла с новой историей сканирования: новый файл получает `scan_history_verified=true` (если не infected) и может обрабатываться. Альтернатива — отдельный согласованный owner/admin workflow перепроверки (например, явный admin rescan/verified re-upload с сохранением provenance и аудитом); в Stage 5.4 не проектируется и не реализуется, требует ADR/подтверждения владельца. До решения — только fail-closed гейты выдачи и конвертации (`processing_allowed`); не считать legacy clean доказательством.

**D-049-O4 — purge активной папки с tombstone-потомками:** текущее поведение (409 при любых дочерних строках, включая deleted/tombstone) — сознательное следствие сохранения FK/истории; безопасный обход — trash→DELETE. Альтернативное предложение: разрешить tombstone родителя при только trashed/deleted потомках без их изменения/удаления; требует решения владельца (не менять принцип сохранения истории).


---

### Финальная проверка согласованности
- `folder_id`/`parent_id`, `status`, trash mode, counters active/trash, cursor/limit max, sort whitelist, search files/folders — определены однозначно.
- restore не возвращает вручную/ранее удалённые объекты (batch; legacy B).
- purge сохраняет историю/FK, `object_id=NULL`, decref ровно один раз; GC только ref_count=0+grace.
- конкурентные перемещения: сервисный `F` xact advisory + recursive check + row-lock trigger defense; MVCC-ограничение trigger зафиксировано.
- upload finish не публикует ready-файл в trashed/deleted папку; pre-create/finish проверяют folder; active sessions отменяются при trash; block staging cleanup сохраняется.
- lock graph ацикличен; job-scoped `J→F→S→R→X→Q→H→O→G`, non-job `F→S/R/X→Q→H→O→G`; finish не держит S при ожидании F; GC совместим; Gate 2 J/F/X/H/O удерживаются только до open/hardlink, не на copy.
- admin permissions: mutation чужих запрещены; cross-owner read/download/preview/thumbnail/owner_id **не разрешены** до утверждения proposed `files:read:any` (D-049-O1); rescan — AdminPrincipal только quarantined, аудируется; все admin-действия аудируются.
- события: public approved list + отдельные internal scan; аудит существующий, без секретов/содержимого.
- preview не отдаёт active HTML/SVG/PDF; CSP/nosniff; версия генератора/инвалидация manifest.
- rescan не выпускает infected; `infected_at` постоянный (не сбрасывается clean/trash/restore/purge), `scan_history_verified=false` (legacy) fail-closed; prior-infected/legacy+clean остаётся quarantined при любом числе/параллельности rescan (D-049-O3); ref_count ровно один раз; concurrency lock; сценарии §21.1.
- quarantined/staged disposal — открытый блокирующий вопрос D-049-O2 (§22.1), не выдан за утверждённое решение.
- active folder purge с tombstone-потомками — 409 (сознательно); альтернатива D-049-O4 — только предложение.
- события: `file.created/updated/moved/scanned` и `folder.*` в текущем коде отсутствуют; internal только `file.scan/ready/quarantined/scan_failed`; `file.updated` не эмитится для scan/rescan.
- миграция 0004 безопасна только при stop-the-world write fence §19.3 (не rolling); обратимость с precheck/backup; rollback/abort не делает legacy verified; frontend не входит в 5.4.


---

## 23. Допуск входов к конвертации (processing gate; Job Manager/Worker Stage 6+, Batch Stage 19)

> Контракт синхронизирован с `TASK_QUEUE.md` §3/§3.1/§6/§8 и `API_SPECIFICATION.md` §4.6. Stage 5.4 не реализует `/jobs`/`/batches`/Worker; раздел фиксирует обязательный инвариант, который Stage 6/19 обязаны реализовать и покрыть тестами (§21.3). До этого legacy `ready` не должен попадать в обработку.

### 23.1. Инвариант

`processing_allowed(file) = (file.status = 'ready' AND file.infected_at IS NULL AND file.scan_history_verified = true)`.

- Это тот же постоянный блок D-049-O3, что и `release_allowed = (infected_at IS NULL AND scan_history_verified = true)`; `processing_allowed = (status='ready' AND release_allowed)`. `status='ready'` **без** `release_allowed` недостаточно. Legacy `ready` после 0004 всегда `processing_allowed=false`; clean rescan/`release` не сбрасывает `infected_at`/`scan_history_verified=false`.
- Дополнительные обязательные условия допуска (проверяются вместе с инвариантом, но не заменяют его): файл принадлежит владельцу задания (owner-only; admin не обходит без отдельного полномочия); `object_id IS NOT NULL` и объект существует в `objects`/хранилище; SHA256/размер/формат соответствуют файлу; формат/размер проходят admission/`resource_class` (существующие проверки Conversion Router/Admission); `job_inputs` ссылается только на файлы того же owner. Для `status='ready'` объект обязан существовать; его отсутствие — fail-closed (не читать/не обрабатывать).
- **Заблокированный файл не обрабатывается и не создаёт результата:** Worker не открывает его объект, не кладёт в workdir и не публикует outputs/files/`job_outputs`/`ref_count`, содержащие его содержимое. Запрет download/preview сам по себе Worker не защищает — проверки обязательны на всех путях ниже.

### 23.2. Все пути и обязательные проверки

| Путь | Когда проверяется | Действие при `processing_allowed=false` |
|---|---|---|
| `POST /jobs` | В транзакции создания до `INSERT jobs`/`job_inputs`/outbox | **409 `release_blocked`** (envelope `API_SPECIFICATION.md §2`; `details.items`/`file_id`, `reason="ever_infected"|"legacy_unverified"`); rollback: ни job, ни `job_inputs`, ни outbox, ни idempotency-записи |
| `POST /batches` | В одной транзакции до создания parent/любого child; проверяется **каждый элемент** и **каждый** `input_file_ids` | **409 `release_blocked`** (`details.items[{index,file_id,reason}]`); полный rollback — нет parent/children/`job_inputs`/outbox; частично созданных заданий нет |
| Создание `job_inputs` | Любой путь вставки — только `Job Manager create_job/create_batch` в той же транзакции после gate; после создания строки неизменяемы | Вставка blocked-ссылки запрещена (409/внутренняя ошибка без коммита); нет API/иного пути изменить `job_inputs` |
| Worker validation (`queued→validating→processing`) | Gate 1: в транзакции перехода `validating→processing` под locks перечитать файлы; size/format/admission re-check | `validating→failed`, `error.code="release_blocked"`, `error.retryable=false`; объект не открывается, workdir без входа, outputs нет |
| Worker перед чтением содержимого | Gate 2: непосредственно перед открытием/чтением/материализацией входа (только fd/hardlink; не copy) в короткой tx: `jobs FOR UPDATE` (J) → проверить `status='processing'`, `lease_token`, `lease_owner`, `lease_expires_at > clock_timestamp()` → F, files FOR SHARE, H/O, затем open fd/hardlink под locks; см. §23.6 | **Stale/expired/lease сменён/status другой (Case B):** объект не открывается; 0 изменений jobs/attempts/events/outbox; rollback, только свой workdir/локальные ресурсы; no-op. **Действующий lease + blocked (Case A):** объект не открывается/quarantine не читается; `processing→failed`, `error.code='release_blocked'`, `retryable=false`, события в той же tx; workdir очищен, outputs нет |
| Непосредственное чтение объекта Worker'ом/плагином | Запрещено открывать `objects/<sha>`/`quarantine` напрямую по `job_inputs` или sha. Только guarded API Storage Manager (например `open_job_input(job_id,file_id,lease_token)`) выполняет Gate 2 под locks (`J FOR UPDATE` → lease/expiry → `F→X→H→O`) и **под locks открывает fd/hardlink** в workdir (без copy/read); после release Worker читает только открытый fd/immutable workdir; sandbox видит только workdir | Прямой обход — дефект безопасности; при отказе gate (stale/expired/blocked/error) чтение невозможно; stale не меняет job, blocked valid → failed release_blocked |
| Ручной retry `POST /jobs/{id}/retry` | В tx `failed/cancelled→queued`: `jobs FOR UPDATE` (J) → `F` → `files FOR SHARE` перечитать все `job_inputs` и проверить `processing_allowed` | **409 `release_blocked`**; статус/attempts/outbox не меняются; blocked job нельзя «оживить» retry; незаблокированный retry затем снова проходит Worker Gate 1/2/3 |
| Автоматический retry `retrying→queued` / backoff | Не считается допуском; Worker на каждом attempt заново проходит Gate 1/2/3 под J/lease | При действующем lease + blocked — `failed` `release_blocked` (`retryable=false`), без дальнейших retry/содержимого; stale/expired lease → Case B no-op без изменений job/attempts/events |
| Recovery sweep / lease expiry / zombie | Recovery/lease sweep берёт `jobs FOR UPDATE`/условный UPDATE, ждёт короткий J lock Gate 2/3, перечитывает `lease_expires_at`/token под lock и переводит `processing/validating→retrying/failed` по `worker_lost`; каждый новый attempt проходит Gate. Зомби/старый Worker со stale/expired lease не может пройти Gate 2/3/promote и не меняет job/attempts/events | Blocked-вход не читается; zombie не публикует outputs; при действующем lease+blocked worker → `failed release_blocked`; stale → no-op |
| Повторная доставка Celery (at-least-once) | Атомарный захват `WHERE status='queued'` + lease (J row); дубль для processing/succeeded/failed — no-op (ack); новый захват проходит Gate под J/lease | Дубль не создаёт второй обработки/обход; failed остаётся failed; stale Worker не меняет job/attempts/events |
| Уже созданные задания на момент миграции 0004 | `queued`/`validating`/`retrying`/`processing` (не завершённые) после backfill: legacy `ready` стал `scan_history_verified=false` | При следующем Gate/attempt → `failed release_blocked` (`retryable=false`); никакое содержимое не читается/не публикуется; см. §19.1/§23.5 |
| Batch runtime (blocked после создания) | Каждый child проходит собственные Gate 1/2/3; parent не отменяет проверки | Blocked child → `failed release_blocked` без outputs; остальные по `on_error` (`continue`/`fail_fast`), parent summary отражает failed; blocked-элемент никогда не даёт результата |
| Promote outputs (Gate 3) | В финальной tx `promote` под locks: `jobs FOR UPDATE` (J) → проверить status/lease_token/lease_expires_at > clock_timestamp() → F → X inputs FOR SHARE → H/O outputs → G; все входы всё ещё `processing_allowed`, `object_id`/sha не изменились | **Stale (Case B):** rollback, никаких outputs/events/изменений job/attempts; только свой workdir/локальные ресурсы; новый Worker продолжает. **Valid lease + blocked (Case A):** публикация отменяется/rollback, outputs/files/`job_outputs`/ref_count не созданы, workdir очищен, job → `failed release_blocked` (`retryable=false`) с событиями в tx; результат с blocked-содержимым не появляется |

**Изменение состояния между созданием и запуском Worker:** задание создаётся при `processing_allowed=true`, но до Worker/чтения файл может стать `trashed`/`quarantined`/`deleted`, `infected_at`/`scan_history_verified=false` (будущий rescan/миграция), object missing/sha mismatch/owner mismatch/размер-формат/admission fail. Gate 1/2 перечитывают **актуальные** строки `files`/`objects` под locks; job_inputs — только ссылки, не снимок состояния. Любое несоответствие → безопасный отказ без чтения; если файл стал non-processing_allowed уже после Gate 2 во время обработки, Gate 3 отменяет promote (содержимое не публикуется) и задача завершается `failed`.

**Почему недостаточно проверки только при создании:** между созданием и запуском, между Gate 2 и promote, а также при retry/recovery/redelivery файл может измениться (trash/restore/rescan/purge/upload, миграция), а Celery доставляет сообщения at-least-once; единственный надёжный барьер — повторная проверка под транзакционными locks непосредственно перед чтением и перед публикацией.

### 23.3. Транзакционность, блокировки, порядок

- Создание задания/batch/retry и Worker Gate 1/2/3 выполняют проверку и соответствующее изменение (`INSERT job(s)+job_inputs+outbox`, `validating→processing`, `failed`, `processing→failed`, promote) в **одной PostgreSQL транзакции**. Ошибка/исключение → rollback: нет частично созданных job/`job_inputs`/outbox и нет частично опубликованных outputs. **Stale** Worker (Case B, §23.4/§23.6) не меняет job/attempts/events/outbox; его отказ — no-op после rollback.
- **Единый порядок блокировок §17.2:** `J(jobs rows FOR UPDATE, ordered job_id) → F(folder-tree xact advisory) → S → R → X(files) → Q → H(SHA advisory) → O(objects rows) → G(objects flock)`. В job-scoped tx `J` берётся **первым**; `F` — до любого чтения/блокировки folders/files; `files` — в отсортированном порядке `file_id` (входы dedupe); `H` — все SHA в отсортированном порядке; `O` — ordered object_id. `FOR SHARE` на creation/Gate 2/Gate 3 inputs не даёт trash/restore/purge/upload-finish/rescan изменить файл во время проверки; `FOR UPDATE` — там, где строки меняются (Gate 1/3 status/objects). Job-only операции (heartbeat, recovery/lease sweep, cancel) берут только `J`; многозадачные tx (batch aggregation/cancel-all) блокируют все jobs ordered `job_id` до `F`. Job-scoped `J` never после F/X; не-job file/folder операции не берут J; см. deadlock proof §17.2.
- **Gate 1** (`validating→processing`): `J FOR UPDATE` + проверка актуального lease_token/`lease_expires_at > clock_timestamp()` + status `validating`; затем `F→X FOR SHARE`, `processing_allowed`/owner/object/format/admission; переход/outbox в той же tx; locks до commit. Stale → no-op без перехода; valid lease + blocked → `validating→failed release_blocked`.
- **Gate 2** (pre-read): `J FOR UPDATE` + `F→X FOR SHARE→H→O`; locks удерживаются только до успешного **open fd или hardlink** (без копирования/чтения большого файла), затем commit/release; детальный протокол, lease-expiry/ждующие Recovery и stale/blocked split — §23.6. После release Worker читает только из уже открытого fd/immutable workdir; Gate 2 никогда не открывает объект при stale/expired lease.
- **Gate 3** (promote): `J FOR UPDATE` + проверка status/lease_token/`lease_expires_at > clock_timestamp()` + `F→X inputs→H/O outputs→G`; проверка входов и публикация в той же tx; stale → rollback без каких-либо записей job/outputs/events; valid lease + blocked → `failed release_blocked` без outputs. Locks до commit.
- Долгие блокировки на время всей конвертации не удерживаются (lease/heartbeat работает как в TASK_QUEUE §4); безопасность обеспечивается Gate 2 (open/hardlink под valid lease) + Gate 3 (повторная проверка перед публикацией). Если lease истёк/сменён после Gate 2, Worker при неудачном heartbeat/следующей проверке прекращает шаги и очищает workdir, а Gate 3/final transition с его `lease_token` невозможны.
### 23.4. Ошибки, статусы, события

- **HTTP API:** `POST /jobs`, `POST /batches` с blocked входом → **409 `release_blocked`** (единый envelope `API_SPECIFICATION.md §2`; `details` с `file_id`/`item index`/`reason`; для batch — все найденные blocked-элементы). `POST /jobs/{id}/retry` с blocked входом → **409 `release_blocked`**. Внешние/несуществующие файлы по-прежнему 404 (ownership/IDOR до раскрытия состояния); обычные validation/format/resources — существующие 400/410/422/503. `release_blocked` не маскируется под `scan_blocked` (403) для готового legacy-файла: это постоянный блок D-049-O3.
- **Job Manager/Worker — два разных случая (новых статусов нет):**
  - **Case A — действующий lease, файл заблокирован (`processing_allowed=false`):** Worker владеет актуальным lease (`status`/`lease_token`/`lease_expires_at > clock_timestamp()` подтверждены под `jobs FOR UPDATE`). Gate 1: `validating→failed`; Gate 2/3: `processing→failed`; `jobs.error={"code":"release_blocked","message":"input is release-blocked","details":{"file_id":...,"reason":"ever_infected|legacy_unverified"},"retryable":false}`; переход + `job.status_changed`/`job.failed` + outbox/audit в одной tx; `job.succeeded`, outputs, `job_outputs`, `ref_count` не создаются; объект не открыт (Gate 2) или уже открытый workdir очищается; не retryable автоматически.
  - **Case B — lease stale/expired, lease_token сменился, job уже в другом статусе (recovery/cancel/новый attempt):** Worker не владеет заданием. Он **не** меняет `jobs.status`/`error`/`attempts`/`finished_at`, **не** пишет `job.failed`/`job.status_changed`/outbox/audit как владелец, **не** закрывает/не изменяет `job_attempts` нового attempt, **не** перезаписывает результаты; rollback/выход no-op; закрывает только собственные fd/hardlink и удаляет только собственный workdir/локальные ресурсы; дубль Celery ack/no-op. Recovery sweep/новый Worker отвечает за attempt/lease; старый Worker не может открыть объект или перевести job в failed после смены lease. Если stale обнаружен после успешного Gate 2 (например, heartbeat не продлил lease/Recovery сменил token), Worker прекращает обработку, очищает workdir и не публикует outputs.
  - **Действующий lease, но объект отсутствует/sha mismatch/open error/формат/admission invalid (не блок-политика):** Gate 1/Gate 2/3 могут завершить `failed` с `error.code="validation"`/`"unsupported"` (retryable=false) без outputs/события `job.succeeded`, в той же tx с jobs/outbox; объект не читается; это не stale Case B. `release_blocked` используется только когда причина — постоянный блок D-049-O3 (`infected_at`/`scan_history_verified`) или legacy fail-closed.
- **Ручной retry:** 409 без перехода/outbox; если job уже `failed` с `release_blocked`, retry также 409 (повторная загрузка файла создаёт новый file с новой историей, после чего можно создать новое задание).
- **Batch:** ошибка на создании → 409 целиком, атомарно; runtime blocked child → child failed без outputs, parent по `on_error`; `fail_fast` отменяет оставшихся queued-детей, `continue` продолжает остальные; никакой blocked child не даёт outputs.
- **События/аудит:** стандартные `job.status_changed`/`job.failed` (с error code `release_blocked`/`validation` по cause, без содержимого/секретов); публичный `job.succeeded` не эмитится; stale Worker не эмитит ничего; имена событий/схема `events` не меняются (внутренние/публичные — этап 7). Audit создания/отказа — по существующим правилам Job Manager; секреты/содержимое не логируются.

### 23.5. Миграция и уже существующие задания

- Backfill 0004/0005 переводит **все** legacy-файлы в `scan_history_verified=false` (включая `ready`) → `processing_allowed=false`. До применения: **stop-the-world write fence §19.3** — maintenance/ingress/DB fence, остановка всех старых API/tusd/hooks/workers/scanner/recovery/preview, проверка quiescence, migration под `LOCK TABLE files, folders IN ACCESS EXCLUSIVE`, затем rollout новой версии; только после этого resume. После backfill любые незавершённые задания (`queued`, `validating`, `retrying`, `processing`) при следующем Gate/attempt завершаются `failed release_blocked` без чтения/публикации. Уже опубликованные до миграции outputs миграция не пересчитывает и не удаляет; новые задания/повторная обработка legacy-входа невозможны до появления нового файла или отдельного ADR D-049-O5.
- Задание, созданное до миграции и оставшееся `queued`, не начинает обработку: Worker захватывает lease, Gate 1 видит `scan_history_verified=false` и переводит в `failed`; никакого объекта/quarantine не открывает. То же для `validating`/`retrying`/recovery/redelivery.
- Прямая проверка на уровне БД не заменяет gate (нельзя создать DB constraint на `job_inputs` с динамическим `files.status`); защита обеспечивается Job Manager API/service + Worker + тестами; прямой SQL-доступ к Worker/БД вне Job Manager запрещён архитектурно.


### 23.6. Gate 2 — транзакционный протокол lease/job lock и безопасного открытия

**Критический инвариант:** Worker со stale/истёкшим lease или без актуального `lease_token` **не открывает содержимое файла**; решение об открытии и проверка lease выполняются под одной блокировкой строки `jobs` до фактического open/hardlink.

**Кто/какие locks и в каком порядке (согласовано с §17.2):**
1. `J`: `SELECT ... FROM jobs WHERE id = :job_id FOR UPDATE` — **первый lock** транзакции Gate 2.
2. `F`: `pg_advisory_xact_lock(NS_FOLDER_TREE, hashtext(:owner_id))` после `J` и **до** любого чтения/блокировки files/folders (owner берётся из защищённой строки job; job_inputs only same owner). Если гипотетически несколько owners — F в отсортированном порядке owner_id после всех J.
3. `X`: `files` строки всех `job_inputs` `FOR SHARE` в порядке `file_id` (dedupe); проверка набора `job_inputs` неизменна/соответствует job.
4. `H`: xact advisory `SHA` для всех входных SHA в отсортированном порядке; затем `O`: `objects` строки `FOR SHARE` в порядке `object_id` (проверка существования/соответствия sha/размера). `G` (локальный objects flock) — только если его берёт существующий `ObjectStore` при open/hardlink; удерживается до завершения open/hardlink.
5. Никаких `Q`/`S`/`R` row locks Gate 2 не требует; folder-tree сериализуется `F`, файлы — `X`, объект — `H/O`.

**Порядок действий Gate 2 (короткая транзакция `READ COMMITTED`):**
1. `BEGIN`; взять `J FOR UPDATE`. Если строка не найдена или `owner_id`/идентичность job не совпали — stale/rollback (ничего не менять).
2. **После получения `J`** проверить по актуальной строке: `status='processing'`, `lease_token = :token`, `lease_owner = :worker_id` (если заполнен), `cancel_requested_at IS NULL`, и `lease_expires_at > clock_timestamp()` (использовать `clock_timestamp()`/DB time после ожидания lock, не `now()` начала tx). Любое несоответствие/истечение → **Case B (stale/expired)**: rollback/release J; **объект не открывать**; никаких изменений job/attempts/events/outbox; очистить только собственный workdir/локальные ресурсы; выйти как stale/no-op.
3. Взять `F`, `X` (FOR SHARE, ordered file_id), перечитать `files`/`objects`; проверить `processing_allowed`, owner, `object_id`, sha/size/mime, admission/формат для каждого входа. Если файл не проходит gate при **действующем** lease → **Case A**: в этой же tx (J уже FOR UPDATE) перевести `processing→failed`, `error.code='release_blocked'`, `retryable=false`, записать `job.status_changed`/`job.failed`/outbox/audit; commit; объект не открывать; workdir очистить; outputs нет.
4. Взять `H` (SHA sorted) и `O` (objects FOR SHARE ordered object_id); проверить существование/соответствие объектов. **Непосредственно перед open/hardlink под тем же удерживаемым `J` ещё раз проверить `lease_expires_at > clock_timestamp()` (и status/lease_token не изменились — их не может изменить никто, пока J удерживается; время могло пройти); если lease истёк — Case B/rollback без open.** Для каждого входа выполнить **только** `open(O_RDONLY|O_NOFOLLOW)` (стабильный fd) **или** `link()`/hardlink в собственный workdir (на same-FS; при EXDEV — open fd) — без копирования, чтения, хеширования или передачи плагину. Ошибка open/hardlink при действующем lease → закрыть уже открытые fd/удалить созданные hardlinks, перевести job `processing→failed` (`validation`, `retryable=false`) в этой же tx с событиями/outbox, commit; содержимое не читать; outputs нет. При stale, обнаруженном до open, — Case B без изменений job.
5. **Точка фиксации:** после успешного open/hardlink всех входов зафиксировать локальный результат (набор открытых fd/путей immutable workdir + `lease_token`/attempt в памяти Worker); выполнить `COMMIT` (или `ROLLBACK` для read-only exit) — **только теперь** освобождаются J/F/X/H/O/G. Locks удерживались только на время проверки и open/hardlink (без копирования большого файла). При любой ошибке/rollback PostgreSQL автоматически снимает все locks; Worker в `finally` закрывает fd и удаляет частично созданные hardlinks/workdir.
6. **После release locks:** Worker копирует/читает вход **только из уже открытого fd или hardlink в immutable workdir**; БД-транзакция и locks не удерживаются на время копирования/конвертации. Объект content-addressed и неизменяем (sealed 0444); open fd удерживает inode, hardlink в workdir увеличивает link count — даже если параллельный purge/GC удалит `objects/<path>` и object row после release, ядро не освободит inode, пока fd открыт/есть hardlink; содержимое остаётся безопасно читаемым. GC/purge не могут изменить содержимое in-place; Gate 3 перед публикацией всё равно перечитает `processing_allowed` и при блокировке/trash не допустит outputs, после чего workdir/fd закрываются.
7. **Истёкший lease до Gate 2:** даже если recovery ещё не обновил строку, `lease_expires_at > clock_timestamp()` ложно → Case B, объект не открывается, job не меняется. Heartbeat **не продлевает** уже истёкший lease: условие продления включает `lease_token=:token AND status IN ('validating','processing') AND lease_expires_at > clock_timestamp()`; 0 строк → Worker считает lease потерянным, прекращает новые шаги, очищает workdir.
8. **Lease сменился до получения `J`:** Worker ждёт `J`; после получения читает актуальные `lease_token`/`status`/`lease_expires_at`; несовпадение → Case B, без open и без записи.
9. **Recovery Manager ждёт блокировку Gate 2:** Recovery также должен брать `J FOR UPDATE` (или условный `UPDATE jobs ... WHERE status IN ('processing','validating') AND lease_expires_at < clock_timestamp()`; при конфликте ждёт строку) перед изменением lease/status. Он ждёт только короткую tx Gate 2 (open/hardlink), не копирование; после commit Gate 2 Recovery получает J, перечитывает `lease_expires_at`/token и, если lease истёк, переводит `worker_lost→retrying/failed`; если Gate 2 уже открыл fd при действующем lease, это допустимо, но новый attempt/Recovery сменит token, и старый Worker не сможет пройти Gate 3/изменить job.
10. **Gate 2 ждёт блокировку Recovery:** Recovery держит `J` на короткое время для перехода; после commit/rollback Gate 2 получает J и перечитывает актуальные поля; если status/lease/token изменились/истекли → Case B; если Recovery откатился и lease ещё действует — Gate 2 может продолжить по общему протоколу. Ни одна сторона не держит F/X при ожидании J, deadlock невозможен (§17.2).
11. **Два Worker с разными lease_token:** оба начинают с `J FOR UPDATE`; первый проверяет/открывает под актуальным token и коммитит; второй после получения J видит несовпадение token/status → Case B; одновременно Gate 2 пройти не могут. Если token/lease валиден только у одного, только он может открыть объект.
12. **Cancel/retry/Gate 1/Gate 3:** все они берут `J FOR UPDATE` первым (и при необходимости F/X после J) и проверяют status/lease_token/`lease_expires_at`; поэтому не могут изменить lease/status между проверкой Gate 2 и open. После release Gate 2 cancel/retry/trash/blocked-изменения сериализуются обычными locks; Worker при следующем шаге/Gate 3 увидит изменение и не опубликует результат.
