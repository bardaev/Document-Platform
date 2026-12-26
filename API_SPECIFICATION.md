# API_SPECIFICATION.md — Контракт API Document Platform

Версия: 1.0 (ЭТАП 0). Принцип API-first: этот контракт един для веб-интерфейса, CLI и сторонних клиентов. Приватных «фронтовых» эндпоинтов нет. Реализация — этап 5+; OpenAPI генерируется FastAPI и является машиночитаемым источником контракта.

---

## 1. Общие положения

| Параметр | Значение |
|----------|----------|
| Base URL | `https://<host>/api/v1` |
| Транспорт | HTTPS (Caddy). Внутренний HTTP только в docker-сети |
| Формат | JSON (UTF-8); загрузка — tus (`/files/tus/`); выдача — потоковая с Range |
| Версионирование | URI `/api/v1`; внутри v1 — только обратно совместимые (аддитивные) изменения; breaking → `/api/v2` |
| Аутентификация | `Authorization: Bearer <access_jwt>` или `Authorization: ApiKey <dpk_...>`; refresh — HttpOnly cookie; WS/SSE — одноразовый ticket |
| Время | ISO 8601 UTC (`2026-12-14T02:30:00Z`) |
| Идентификаторы | UUID v4 (кроме `events.seq` — bigint) |
| Request ID | Каждый ответ содержит `X-Request-Id`; ошибки включают его в тело |

### 1.1 Principals

- **User JWT**: access 15 мин (HS256), claims: `sub` (user_id), `role`, `iat`, `exp`, `jti`, `typ=access`.
- **API Key**: префикс `dpk_`, scopes: `files:read`, `files:write`, `jobs:read`, `jobs:write`, `notifications:read`, `admin:*` (только admin). Проверка scope на каждом эндпоинте.
- **WS/SSE ticket**: одноразовый, TTL 30 с, получается авторизованным POST `/auth/ws-ticket`.

### 1.2 Матрица доступа (укрупнённо)

| Группа | user | admin | API key scope |
|--------|------|-------|---------------|
| auth/me, password, api-keys, sessions | свои | свои | — (только JWT) |
| files, folders | свои | свои; чужие только при отдельном утверждённом полномочии `files:read:any` (proposed/open, не утверждено; `admin`/`admin:*` его не дают); rescan — AdminPrincipal только quarantined | files:read / files:write; `files:read:any` — proposed |
| uploads | свои | свои (существующий `GET /uploads/{id}` этапа 4: admin `allow_admin=True` — legacy-исключение, вне Stage 5.4; кандидат на согласование с capability-моделью) | files:read / files:write |
| jobs, batches | свои | все | jobs:read / jobs:write |
| converters (каталог capabilities) | да | да | jobs:read |
| plugins управление | нет | да | admin:* |
| users, settings, audit, backups, maintenance | нет | да | admin:* |
| system overview/resources | да (без секретов) | да (полно) | jobs:read |
| events/notifications | свои | свои + system-канал | notifications:read / jobs:read |

## 2. Ошибки

Единый envelope (все 4xx/5xx):

```json
{
  "error": {
    "code": "admission_rejected",
    "message": "Недостаточно свободного места на диске для приёма задачи",
    "details": {"disk_free_bytes": 10737418240, "required_bytes": 21474836480},
    "request_id": "3f2b...-uuid"
  }
}
```

| HTTP | code | Когда |
|------|------|-------|
| 400 | `validation_error` | Невалидное тело/параметры (details — по полям) |
| 401 | `unauthorized` | Нет/невалиден/истёк токен, ключ, ticket |
| 403 | `forbidden` | Нет прав/scope; `scan_blocked` — файл заблокирован политикой |
| 404 | `not_found` | Сущность не существует или не принадлежит principal |
| 409 | `conflict` / `name_conflict` / `idempotency_conflict` / `release_blocked` | Конфликт имени/состояния; `release_blocked` — постоянный блок выпуска/выдачи и обработки (infected/legacy unverified, D-049-O3); тот же Idempotency-Key с другим телом |
| 410 | `gone` | Объект удалён retention/GC |
| 413 | `payload_too_large` / `tree_too_large` | Превышен лимит размера (загрузки/тела) или лимит полного дерева `tree=1` (details `{max_nodes, max_depth}`) |
| 415 | `unsupported_media_type` | Неподдерживаемый тип содержимого |
| 416 | `range_not_satisfiable` | Range неудовлетворим/множественный/некорректен (файл: details `{size}`, `Content-Range: bytes */<size>`) |
| 422 | `unsupported_conversion` | Нет маршрута input→target/profile (см. Conversion Router) |
| 422 | `quality_failed` | Результат не прошёл QA (вердикт fail) |
| 429 | `rate_limited` | Превышен лимит; заголовок `Retry-After` |
| 429 | `quota_exceeded` | Квота пользователя (место/активные задачи) |
| 503 | `admission_rejected` | Перегрузка/нет ресурсов; недоступность clamd в required-режиме (fail-closed); `Retry-After` |
| 503 | `service_unavailable` | Зависимость недоступна (БД/Redis) |
| 500 | `internal` | Внутренняя ошибка (request_id для диагностики) |

Ошибки не раскрывают внутренности (stack traces, SQL, пути FS) наружу; детали — только в логах/трассировке.

## 3. Пагинация, фильтры, идемпотентность

- **Keyset-пагинация**: `?limit=<1..200, default 50>&cursor=<opaque>`. Ответ: `{"items": [...], "next_cursor": "..."|null}`. OFFSET не используется.
- **Сортировка**: `sort=<field>` (`created_at`, `name`, `size`, `priority`; префикс `-` для DESC). Поля whitelisted.
- **Фильтры**: per-endpoint (status, family, mime, folder_id, q — поиск по имени).
- **Idempotency-Key**: обязателен для `POST /jobs`, `POST /batches`; рекомендуется для upload-create. Хранится в `jobs.idempotency_key` (unique per owner). Повтор с тем же ключом и телом → исходный ответ (200); с другим телом → 409 `idempotency_conflict`. TTL ключа — 30 дней.
- **Rate limit headers**: `X-RateLimit-Limit`, `X-RateLimit-Remaining`, `X-RateLimit-Reset` (unix seconds); при 429 — `Retry-After`.
- **Условные запросы**: ETag (SHA256 объекта) для download; `If-None-Match` → 304; `If-Range` для Range.

## 4. REST эндпоинты

### 4.1 Authentication

| Метод | Путь | Описание | Тело/параметры | Ответ |
|-------|------|----------|----------------|-------|
| POST | `/auth/login` | Вход | `{username, password}` | 200 `{access_token, token_type:"bearer", expires_in:900, user}` + Set-Cookie refresh |
| POST | `/auth/refresh` | Ротация refresh | cookie `dp_refresh` | 200 `{access_token, expires_in}` + новый cookie; reuse → 401 + отзыв семейства |
| POST | `/auth/logout` | Выход | cookie + access | 204; отзыв семейства refresh |
| GET | `/auth/me` | Текущий principal | — | 200 `{id, username, role, created_at, quota}` |
| POST | `/auth/password` | Смена пароля | `{current_password, new_password}` | 204; отзыв всех refresh-семейств |
| GET | `/auth/sessions` | Активные сессии | — | 200 `{items:[{family_id, created_at, ip, user_agent, current}]}` |
| DELETE | `/auth/sessions/{family_id}` | Завершить сессию | — | 204 |
| POST | `/auth/ws-ticket` | Ticket для WS/SSE | — | 200 `{ticket, expires_in:30}` |
| GET | `/auth/api-keys` | Список ключей | — | 200 `{items:[{id, name, key_prefix, scopes, expires_at, last_used_at, created_at}]}` |
| POST | `/auth/api-keys` | Создать ключ | `{name, scopes[], expires_at?}` | 201 `{...key, secret}` — secret показывается один раз |
| DELETE | `/auth/api-keys/{id}` | Отозвать ключ | — | 204 |

Login rate limit: 5/мин на IP+username; блокировки — SECURITY.md §10. Cookie refresh: `dp_refresh`, HttpOnly, Secure, SameSite=Strict, Path=`/api/v1/auth`, Max-Age 30 дней.

Уточнения этапа 5.1 (D-045): `login` — только `Content-Type: application/json` (иначе 415 `unsupported_media_type`); объект `user` = `{id, username, role, created_at}`; заблокированный аккаунт → 429 `rate_limited` + `Retry-After` (ошибки «неверный пароль»/«нет пользователя» неразличимы — 401 `unauthorized`); `/auth/me` → `{id, username, role, created_at, quota}` (`quota` = `quota.user_bytes`, int|null); неверный `current_password` при смене → 400 `validation_error`; refresh/logout/password требуют заголовок `X-Requested-With: dp` и проверку Origin/Referer (иначе 403 `forbidden`); сессии — семейства `refresh_tokens` (`current` определяется по предъявленной `dp_refresh` cookie); `DELETE /auth/sessions/{family_id}` для чужой/несуществующей сессии → 404; `POST /auth/ws-ticket` → `{ticket, expires_in: 30}` (погашение — WS/SSE gateway этапа 8, атомарный GETDEL); auth-эндпоинты управления (me/password/sessions/ws-ticket) принимают только JWT (ApiKey → 403).

Уточнения этапа 5.2 (D-046, поля и коды контракта не изменяются): `GET /auth/api-keys` возвращает только действующие ключи (не отозванные и не истёкшие: `revoked_at IS NULL` и `expires_at` отсутствует или в будущем), новые первыми; `POST` — валидация `name` 1..100 после trim, запрещены все Unicode control-символы категории Cc (C0, DEL, C1, включая U+0085/U+009F) в любой позиции, непустой список разрешённых `scopes` (`admin:*` только admin, иначе 403 `forbidden`), `expires_at` timezone-aware и строго в будущем; дубликат имени у владельца → 409 `name_conflict`; 201 содержит `secret` один раз (`dpk_` + 43 url-safe символа, `key_prefix` = первые 12 символов); `DELETE` идемпотентен — 204 для собственного существующего ключа (включая уже отозванный), 404 для чужого/неизвестного; API key отклоняется на всех `/auth/*` management-эндпоинтах (403); при аутентификации API key невалидный/отозванный/просроченный ключ или неактивный/заблокированный владелец → 401 `unauthorized` (единое generic-сообщение), недостаточный scope → 403 `forbidden`, чужая/несуществующая сущность → 404 `not_found`.

### 4.2 Users (admin)

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/users` | Список (cursor) |
| POST | `/users` | Создать `{username, role, password}` (регистрация закрыта, D-021) |
| GET | `/users/{id}` | Карточка + квоты |
| PATCH | `/users/{id}` | `{is_active, role, quota}` |
| POST | `/users/{id}/unlock` | Снять блокировку перебора |
| DELETE | `/users/{id}` | Деактивация (данные не удаляются; удаление данных — отдельная явная процедура с бэкапом) |

Уточнения этапа 5.3 (D-047, поля/эндпоинты §4.2 не расширяются; согласованные defaults): все `/users*` — только `AdminPrincipal` (JWT admin или API key с `admin:*` и текущей ролью admin; иные → 401/403). `GET /users` — keyset `?limit=(1..200, default 50)&cursor=<opaque>`, сортировка `created_at DESC, id DESC`, ответ `{items:[{id, username, role, is_active, failed_attempts, locked_until, last_login_at, created_at, updated_at}], next_cursor}` (невалидные limit/cursor → 400 `validation_error`). `POST /users` → 201 карточка: `username` 3..64 `[A-Za-z0-9._-]`, `role` ∈ {admin, user}, `password` по политике SECURITY §4 (Argon2id); дубликат username → 409 `name_conflict`; невалидное тело/лишние поля → 400 `validation_error`. `GET /users/{id}` → 200 карточка `{...summary, quota, quota_used_bytes}`; неизвестный id → 404 `not_found`. `PATCH /users/{id}` — только `is_active`, `role`, `quota` (`extra=forbid`; `null` для role/is_active → 400; `quota: int>=0 | null`, `null` = сброс индивидуальной квоты к системной); успех → 200 карточка; пустое тело → 400. `quota` — эффективная квота хранения (байты): индивидуальное переопределение `user_quotas.user_bytes`, иначе системная `quota.user_bytes`; `quota_used_bytes` = файлы пользователя (status != deleted) + зарезервированный `declared_size` активных upload-сессий. `GET /auth/me` возвращает эффективную `quota` (уточнение к §4.1: per-user override, иначе `quota.user_bytes`). Попытка деактивации/понишения последнего активного admin → 409 `conflict`; `POST /users/{id}/unlock` → 204 идемпотентно; `DELETE /users/{id}` → 204 идемпотентно (без физического удаления; отзыв refresh-семейств).

### 4.3 Files

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/files` | Список: `folder_id, status, q, mime, sort, cursor, limit`. По умолчанию status=ready |
| GET | `/files/{id}` | Метаданные `{id, name, size, sha256, mime_type, status, scan_status, folder_id, created_at, origin_job_id, preview_available}` |
| GET | `/files/{id}/download` | Потоковая выдача; `Range: bytes=start-end` → 206 + `Content-Range`; ETag=sha256; `Content-Disposition: attachment` |
| GET | `/files/{id}/preview` | Inline-превью (PDF/image/text); sanitization; CSP sandbox-заголовки |
| GET | `/files/{id}/thumbnail` | WebP 320px из `metadata/thumbnails/<sha>/v<gen>/` (версия генератора; см. уточнения 5.4) |
| PATCH | `/files/{id}` | `{name?, folder_id?}` — переименование/перемещение |
| POST | `/files/{id}/trash` | В корзину (status=trashed) |
| POST | `/files/{id}/restore` | Из корзины |
| DELETE | `/files/{id}` | Безвозвратное удаление (только из trashed; явное действие; ref_count--) |
| POST | `/files/{id}/rescan` | Повторное сканирование (admin) |

Публичные «download-url» с подписанными ссылками в v1 не выдаются: скачивание только авторизованным стримом.

Download: чанки 8 MiB, один Range за запрос (multipart ranges не поддерживаются в v1), `Accept-Ranges: bytes`, поддержка докачки. Права: владелец; admin — только свои без отдельного утверждённого полномочия `files:read:any` (proposed/open); каждое скачивание — аудит (батчинг для частых запросов).

### 4.4 Folders

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/folders` | `?parent_id=` (дети) или `?tree=1` (дерево владельца) |
| POST | `/folders` | `{name, parent_id?}` |
| GET | `/folders/{id}` | Метаданные + счётчики |
| PATCH | `/folders/{id}` | `{name?, parent_id?}` (запрет циклов) |
| POST | `/folders/{id}/trash` | Каскадно в корзину (файлы+подпапки) |
| POST | `/folders/{id}/restore` | Восстановление |
| DELETE | `/folders/{id}` | purge (только пустая/trashed; явное действие) |

Уточнения этапа 5.4 (D-048; полная спецификация — `docs/architecture/STAGE_5_4_FILE_MANAGER_ARCHITECTURE.md`):
- **Права:** user — только свои файлы/папки; admin НЕ получает прав mutation чужих объектов (PATCH/trash/restore/purge/создание/перемещение чужих папок → 404). **Роль `admin` и scope `admin:*` НЕ дают автоматического cross-owner read/download/preview/thumbnail и не открывают `owner_id`.** Предлагаемое отдельное полномочие `files:read:any` — proposed/open (D-049-O1), требует утверждения владельца; до утверждения admin работает только со своими файлами/папками: `owner_id != self` → 403 `forbidden`, foreign id → 404 `not_found`. Отдельная административная политика `rescan`: `AdminPrincipal`, только `quarantined` (включая infected), любой owner, с аудитом. API keys: `files:read` — owner read/download/preview/thumbnail; `files:write` — owner mutations; `admin:*` (+ role admin) — rescan; `files:read:any` — proposed scope (не выдаётся автоматически, не выводится из `admin:*`). Foreign/несуществующий объект для user → 404; quarantined owner download/preview → 403 `scan_blocked`; deleted → 410 `gone`; trashed download/preview/patch → 409 `conflict`. **D-049-O3 release-гейт:** `release_allowed = (infected_at IS NULL AND scan_history_verified=true)`; `release_blocked` файл (любой legacy после 0004 или когда-либо infected) не выдаётся и не восстанавливается: `ready` + `release_blocked` → `GET/HEAD download`, `preview`, `thumbnail` → **409 `release_blocked`** (до чтения/стриминга/Range/304/генерации/кэша; `preview_available=false`; metadata/list владельцу доступны), `trashed` restore (файл или folder batch) → **409 `release_blocked`** (файл остаётся trashed, batch атомарно без частичных изменений), `deleted` → 410; маркеры `infected_at`/`scan_history_verified` никогда не сбрасываются rescan/restore/trash/purge/cleanup; legacy `scan_status='clean'` не доказательство. **Допуск к обработке:** `processing_allowed = (status='ready' AND infected_at IS NULL AND scan_history_verified=true)` — тот же постоянный блок; legacy `ready` не допускается в `POST /jobs`, `POST /batches`, `job_inputs`, Worker validation/pre-read/promote, retry/recovery/redelivery; заблокированный вход → 409 `release_blocked` при создании/retry, Worker → `failed` `release_blocked` (`retryable=false`) без чтения/выходов (детали §4.6, TASK_QUEUE.md §3.1, architecture §21.3/§23). **Открытые вопросы D-049 (proposed/open):** disposal `quarantined`/`staged` файлов (D-049-O2, варианты discard/DELETE/admin — выбор владельца; до решения folder trash/purge при таких файлах → 409); rescan ранее `infected` с clean-результатом **не переводит в ready** до решения D-049-O3; purge активной папки с tombstone-потомками → 409 (сознательно; D-049-O4 — только предложение); **D-049-O5 — безопасный возврат доступа к legacy `ready`/`trashed` (proposed/open; не проектируется; штатно — повторная загрузка как новый файл с новой историей, альтернативный owner/admin revalidation workflow требует отдельного ADR; до решения — только fail-closed).**
- **Files list `GET /files`:** `folder_id` — UUID | `root`; **опущено = без фильтра по папке**; `root` = `folder_id IS NULL`; `status=ready` (default) | `trashed` | `quarantined` (admin-only в своём scope; чужой owner — только при утверждённой `files:read:any`); `q` — поиск по имени (1..255, escape); `mime` — exact; `sort` — `name|size|created_at|updated_at` с `-`; `cursor` opaque keyset; `limit` 1..200 (default 50); `owner_id` — только при утверждённой capability `files:read:any` (proposed/open; по умолчанию `owner_id != self` → 403). Ответ `{items:[FileMetadata], next_cursor}`; `FileMetadata` — поля §4.3 (`preview_available` = capability `status='ready' AND release_allowed (infected_at IS NULL AND scan_history_verified=true)` + previewable; для `release_blocked` = false).
- **Folders:** `GET /folders` — поуровневый режим `parent_id` (`root`/UUID/опущено = root для active; для trashed опущено = все trashed), `status=active|trashed`, `q`, `sort=name|created_at|updated_at`, `cursor`, `limit` 1..200; `owner_id` — только при утверждённой `files:read:any` (proposed/open; по умолчанию `owner_id != self` → 403); `tree=1` — совместимый полный активный снимок без пагинации (UI использует уровни); жёсткий лимит: не более 1000 активных узлов и глубина не более 32 (корень — уровень 1), при превышении — `413 tree_too_large` без частичного дерева (обычный поуровневый `parent_id` list и cursor/limit-пагинация этим лимитом не ограничиваются). `GET /folders/{id}` — `counts` раздельно: `active:{files_direct,folders_direct}`, `trash:{files_direct,folders_direct}` (только direct, без recursive). `POST/PATCH` — только active и только владелец; `PATCH` запрещает self/потомка; конфликты имён → 409 `name_conflict`. `POST trash` — каскад одним `trash_batch_id`, отменяет active upload_sessions поддерева, при `staged/quarantined` файлах → 409. `POST restore` — restorable только папки `deleted_at IS NULL AND trashed_at IS NOT NULL AND trash_batch_id=B` (обход root/кандидатов) и файлы `status='trashed' AND deleted_at IS NULL AND trash_batch_id=B` в них; purged `status='deleted'` и tombstone `deleted_at IS NOT NULL` с сохранённым B **пропускаются** (не active/ready, не получают ref_count, маркеры/`deleted_at`/`trashed_at`/batch сохраняются, допустимые не блокируют); parent active, атомарно при конфликтах имён/объектов и `release_blocked` только выбранного файла (→ 409 `release_blocked`, ничего не восстановлено; legacy trashed unknown/clean не восстанавливается); tombstone никогда не получает `trashed_at=NULL` (CHECK сохранён); purge сохраняет `infected_at`/`scan_history_verified`. `DELETE` — логический purge/tombstone (`deleted_at`), active только пустая, trashed каскадно purge trashed-файлов (ref_count-- ровно один раз, object_id=NULL, история сохраняется).
- **Download:** только `ready`; owner (admin — только свои без утверждённой `files:read:any`; proposed/open); `Range` один диапазон → 206/416 (`range_not_satisfiable`, `Content-Range: bytes */size`), `If-None-Match` → 304, `If-Range`, ETag=`"<sha256>"`, `Content-Disposition: attachment`, потоковые 8 MiB чанки; HEAD поддержан (headers без тела, Range игнорируется, без audit/slot); audit `file.download` синхронно на GET-стрим; лимит 4 одновременных стрима/user через Redis Lua slots (`rate_limit.download_concurrent`), fail-open при недоступности Redis (SECURITY §9).
- **Preview/thumbnail:** lazy-генерация по запросу с версионированным кэшем (`PREVIEW_GENERATOR_VERSION`, manifest, `metadata/previews|thumbnails/<sha>/v<gen>/`), только WebP для PDF/image и `text/plain` для text; SVG/HTML/RTF → 415; CSP `sandbox`, `X-Content-Type-Options: nosniff`; та же авторизация/статусы, что download (owner; admin — только свои без утверждённой `files:read:any`); только `ready AND release_allowed`, иначе 409 `release_blocked` до генерации/кэша; legacy ready не обслуживается; если файл стал blocked/trashed/deleted во время генерации — не публиковать/не отдавать.
- **Rescan:** `POST /files/{id}/rescan` — только `AdminPrincipal`, только `quarantined` (ready/trashed 409, deleted 410); scan вне tx под PG session advisory `scan:<file_id>`; **постоянный признак `files.infected_at`** (выставляется при любом `scan_status='infected'`, никогда не сбрасывается) и **`files.scan_history_verified`** (**false для ВСЕХ legacy-строк** после 0004: `staged/quarantined/ready/trashed/deleted`; `scan_status='clean'` не доказывает отсутствие прошлого infected — fail-closed) — если `infected_at IS NOT NULL OR scan_history_verified=false`, ни один rescan (включая повторные/параллельные clean/skipped) **не переводит в ready**: status остаётся `quarantined`, `scan_status/report` могут обновиться (например, `scan_status='clean'`), attach/ref_count не выполняются, download blocked; release требует отдельного решения владельца D-049-O3 и до него запрещён. Только для файла с `infected_at IS NULL AND scan_history_verified=true` clean/skipped → ровно один attach/ref_count++. infected/suspicious/error остаются quarantined (никогда не выдаются; при infected `infected_at := COALESCE(infected_at, now())`); audit `file.rescan` + публичное `file.scanned` (ровно одно на завершённый scan, payload включает `release_blocked`; `file.updated` не эмитится). Поля/backfill — в migration 0004 (проект, требует отдельного согласования): `infected_at` для `scan_status='infected'` (оценка времени), `scan_history_verified=false` для всех legacy; release/backfill — fail-closed; restore/download/preview legacy — 409 `release_blocked` (подробно в `docs/architecture/STAGE_5_4_FILE_MANAGER_ARCHITECTURE.md` §4.2/§19.1).
- **События:** публичная таксономия — §8 (обновлённый список); `file.created` — новое публичное событие Stage 5.4 (в текущем коде отсутствует; не internal); `file.scanned` — публичное событие результата сканирования (payload `{scan_status,status,source:"upload"|"rescan",release_blocked,flags?}`; для prior-infected/legacy-unverified clean: `status="quarantined"`, `release_blocked=true`); `file.updated` не эмитится для scan/rescan; внутренние технические события (`file.scan`, `file.ready`, `file.quarantined`, `file.scan_failed`) — только фактически существующие в коде internal-события, сохраняются отдельно и не входят в публичную ленту (см. §8).

### 4.5 Uploads (tus)

Клиент работает с tusd через Caddy по пути `/files/tus/` (протокол tus 1.0.0):

| Метод | Путь | Назначение |
|-------|------|------------|
| OPTIONS | `/files/tus/` | Discovery: `Tus-Version: 1.0.0`, `Tus-Extension: creation,creation-with-upload,termination,concatenation,creation-defer-length` (фактические расширения tusd 2.5; **expiration не поддерживается tusd** — TTL серверный, D-044), `Tus-Max-Size: 5368709120` |
| POST | `/files/tus/` | Creation: `Upload-Length` (или `Upload-Defer-Length: 1`), `Upload-Metadata: filename <b64>,folder_id <b64>,filetype <b64>`; Authorization обязателен (Bearer JWT / ApiKey `files:write`) |
| HEAD | `/files/tus/{id}` | `Upload-Offset`, `Upload-Length` (докачка) |
| PATCH | `/files/tus/{id}` | Чанки (`Content-Type: application/offset+octet-stream`); рекомендуемый размер чанка 8–32 MiB |
| DELETE | `/files/tus/{id}` | Отмена загрузки |

Hooks tusd → один внутренний endpoint `POST /internal/tus` (не публичный: Caddy отдаёт 404 на `/internal/*`, только docker-сеть; аутентификация вызовов — `X-Internal-Token`, инжектируется Caddy на tus-маршруте и форвардится tusd вместе с Authorization). Тело — JSON tusd `{Type, Event:{Upload, HTTPRequest}}`; ответ — `{HTTPResponse?, RejectUpload?, ChangeFileInfo?, StopUpload?}`:

- `pre-create` (синхронный): проверка JWT/API-key, Admission (size cap, quota, disk, доступность clamd в on/required, права на folder), создание `upload_sessions`; возврат UUID как upload id (`ChangeFileInfo.ID`) и нормализованных metadata. Отказ (`RejectUpload` + `HTTPResponse`) → tusd отдаёт 4xx клиенту до приёма байтов.
- `post-receive`: монотонное обновление offset active-сессии; throttle — tusd `-progress-hooks-interval` (5 s).
- `pre-finish` (синхронный, критический): сверка declared/actual size, квота по фактическому размеру при `quota.user_bytes` (429 quota_exceeded, для deferred-length в т.ч.), потоковый SHA256 (8 MiB), handoff-hardlink → `StorageManager.promote`: quarantine + `files(status=quarantined)` + outbox `file.scan` в одной транзакции; scan синхронный (D-043, relay/worker — этапы 6–7). Ошибка hook → ошибку клиенту (ложного успеха нет). Повторный/конкурентный pre-finish сериализуется per-upload flock'ом и ждёт завершения синхронного сканирования первой операции; идемпотентное подтверждение успеха возвращается только для терминального состояния файла (ready либо финальный вердикт); промежуточное состояние (scan pending после сбоя) доводится recovery-процедурой (`recover_pending_promote`: rescan + finalize/complete_promote) — при невозможности вернуть успех → 503.
- `post-finish` (асинхронный в tusd): идемпотентное подтверждение того же handoff (та же проверка терминальности и recovery); повтор не создаёт дубликатов файлов/событий и не увеличивает ref_count.
- `post-terminate`: active → cancelled, очистка staging-файлов tusd; опубликованные файлы не затрагиваются; повтор безопасен.

Статус загрузки для клиента: `GET /api/v1/uploads/{id}` (аутентификация; только свои загрузки, admin — все; чужие/несуществующие → 404) → `{id, status, offset, declared_size?, file_id?, scan_status?, sha256?, created_at, expires_at, finished_at?}`; финал — WS-событие `file.ready` / `file.quarantined` (этап 7). Незавершённые сессии живут 24 ч (`retention.upload_sessions_hours`), просроченные переводятся в expired и чистятся `storage-cleanup`.

### 4.6 Jobs / Batches

| Метод | Путь | Описание |
|-------|------|----------|
| POST | `/jobs` | Создать конвертацию. Header `Idempotency-Key`. Тело ниже. Входы проверяются на `processing_allowed` под locks до создания; blocked → 409 `release_blocked` (ничего не создано). 202 `{job}`; повтор ключа → 200 |
| POST | `/batches` | Пакет: `{items:[{input_file_ids, target_format, profile?, options?}], policy:{on_error:"continue"\|"fail_fast"}, priority?}`; проверяются все элементы/входы под locks, blocked в любом → 409 `release_blocked` с полным rollback (нет parent/children/`job_inputs`/outbox); иначе 202 `{parent, children[]}` |
| GET | `/jobs` | Фильтры: `status, family, type, parent_id, q, from, to, sort, cursor` |
| GET | `/jobs/{id}` | Полная карточка: status, progress, stage, attempts, plan, error, quality_verdict, inputs[], outputs[], timestamps |
| GET | `/jobs/{id}/attempts` | История попыток |
| GET | `/jobs/{id}/quality-report` | QualityReport (QUALITY_ASSURANCE.md §6) |
| POST | `/jobs/{id}/cancel` | → cancel_requested (queued/validating/processing/retrying); 202 `{job}` |
| POST | `/jobs/{id}/retry` | Ручной повтор failed/cancelled → queued (новая попытка, аудит) только если все входы `processing_allowed` под locks; blocked → 409 `release_blocked` без перехода/outbox |
| GET | `/jobs/{id}/outputs` | Список файлов-результатов (скачивание через `/files/{id}/download`) |
| GET | `/batches/{id}` | Parent + сводка детей `{total, succeeded, failed, cancelled, progress}` |
| POST | `/batches/{id}/cancel` | Отмена всех незавершённых детей |

Тело `POST /jobs`:

```json
{
  "type": "convert",
  "input_file_ids": ["uuid"],
  "target_format": "pdf",
  "profile": "fidelity_first",
  "options": {"pdf": {"pdfa": false, "linearize": true}},
  "priority": 5
}
```

Ответ 202:

```json
{
  "job": {
    "id": "uuid", "status": "queued", "family": "office", "type": "convert",
    "priority": 5, "progress": 0, "stage": null,
    "profile": "fidelity_first", "plan": {"plugin": "office-libreoffice", "steps": ["convert"]},
    "created_at": "2026-12-14T12:00:00Z"
  }
}
```

Правила: конвертация в HTTP-запросе не выполняется; при нехватке ресурсов задача остаётся `queued` (dispatch gating, Adaptive Resource Management D-042), 503/429 только для disk-critical / clamav-down / maintenance / quota; `unsupported_conversion` (422) содержит `details.available_targets` из capabilities. Статусы и переходы — TASK_QUEUE.md.

**Допуск входов к обработке (processing gate, D-049-O3; обязательно для Job Manager/Worker Stage 6+ и Batch Stage 19):**
- Инвариант: `processing_allowed = (file.status = 'ready' AND file.infected_at IS NULL AND file.scan_history_verified = true)`; дополнительно owner файла = owner задания (cross-owner по умолчанию запрещён; внешний/неизвестный → 404), `object_id IS NOT NULL`/объект существует, SHA256/размер/формат соответствуют файлу, admission/`resource_class` пройдены. Одного `status='ready'` недостаточно: legacy `ready` после 0004/0005 (`scan_history_verified=false`) и любой `infected_at IS NOT NULL` не допускаются; clean rescan блок не снимает.
- `POST /jobs`: в одной tx под `F` xact (owner) + `files FOR SHARE` (все входы ordered) проверить каждый `input_file_ids` → при успехе `INSERT jobs` + `INSERT job_inputs` + outbox `job.dispatch`; любой blocked → **409 `release_blocked`** (envelope §2, `details` с `file_id`, `reason="ever_infected"|"legacy_unverified"`), rollback: ни job, ни `job_inputs`, ни outbox/idempotency-записи. Повтор с тем же Idempotency-Key/телом возвращает исходный job (200), но не обходит Worker gate.
- `POST /batches`: проверить **каждый элемент** и **каждый** `input_file_ids` (включая дубли) до вставки; blocked в любом → **409 `release_blocked`** (`details.items[{index,file_id,reason}]`) и полный rollback (нет parent/ни одного child/`job_inputs`/outbox); ошибка середины batch — то же. Валидный batch при последующей блокировке: affected child → `failed` `release_blocked` без outputs, остальные по `on_error`.
- `job_inputs` создаются только Job Manager в той же tx после gate; после создания неизменяемы, не являются снимком состояния (Worker перечитывает `files`/`objects` под locks). **Текущая попытка/токен (Variant A):** `SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a`; источник истины `lease_token` — `job_attempts.lease_token` текущей попытки (колонки `jobs.lease_token` нет, миграция не нужна); `jobs.lease_owner/lease_expires_at/heartbeat_at` — lease-метаданные. Все проверки под `J FOR UPDATE` → `A(job_attempts текущая строка FOR UPDATE)`; stale/нет A/другой attempt_no/token → Case B без записей; старый Worker не может изменить A нового attempt.
- Worker: **lock order `J(jobs FOR UPDATE, ordered job_id) → A(job_attempts текущая попытка FOR UPDATE, ordered job_id/attempt_no) → F(folder-tree xact advisory) → S → R → X(files) → Q → H(SHA advisory) → O(objects) → G`**; job-scoped tx берут `J` первым, `A` текущей попытки после J и до F (операции с token/attempt/lease), `F` до чтения folders/files, `X` ordered file_id, `H` sorted SHA, `O` ordered object_id. Gate 1 в tx `validating→processing`: `J FOR UPDATE` → `A FOR UPDATE` текущей попытки → проверить `status='validating'`/`a.lease_token`/`a.worker_id`/`a.finished_at IS NULL`/`jobs.lease_expires_at > clock_timestamp()` → `F` → `files FOR SHARE` (ordered) → перечитать все входы и проверить gate/object/format/admission. Gate 2 непосредственно перед открытием/чтением: **J первым → A текущей попытки** → проверить `status='processing'`/`a.lease_token`/`a.worker_id`/`a.finished_at IS NULL`/`jobs.lease_owner`/`jobs.lease_expires_at > clock_timestamp()` (после получения J/A и повторно перед open) → `F` → `files FOR SHARE` ordered → `H`/`O` → проверить `processing_allowed`/object_id/sha и **под locks выполнить только open fd/hardlink** в собственный workdir (без copy/read), затем commit/release; Worker/плагин не открывают `objects/<sha>`/`quarantine` напрямую; copy/read идёт после release из стабильного fd/immutable workdir (inode удерживается даже при purge/GC; Gate 3 всё равно отменит публикацию при блокировке). Gate 3 в финальной tx promote: `J FOR UPDATE` → `A FOR UPDATE` текущей попытки → проверить status/`a.lease_token`/`a.worker_id`/`a.finished_at IS NULL`/expiry → F→X→H/O→G → проверить все входы (`processing_allowed`, object_id/sha) до записи outputs/files/`job_outputs`/ref_count и закрыть A (finished/status/error) в той же tx.
- **Ошибки/статусы (два случая):** **Case A — действующий lease/current A + blocked:** Gate 1 → `validating→failed`, Gate 2/3 → `processing→failed`, текущая A закрывается (`finished_at/status/error`); `jobs.error={"code":"release_blocked","message":"input is release-blocked","details":{"file_id":...,"reason":"ever_infected|legacy_unverified"},"retryable":false}`; `job.status_changed`/`job.failed`/outbox/audit в tx; никаких outputs/files/`job_outputs`/ref_count/`job.succeeded`; объект не открыт (Gate 2) или workdir очищен (Gate 3). **Case B — lease stale/expired, `attempt_no`/`lease_token` сменился, текущая A закрыта/нет, job в другом статусе:** Worker не меняет `jobs.status/error/attempts/finished_at`, не пишет `job.failed`/события/outbox/audit, не трогает `job_attempts` (ни новую, ни старую попытку) и не перезаписывает результат; rollback/no-op, закрывает только свои fd/hardlink и удаляет свой workdir. Действующий lease + object missing/sha/format/admission (не блок-политика) → `failed` `validation`/`unsupported`, `retryable=false`, закрыть A, без outputs. Новых статусов нет; 403 `scan_blocked` не используется для ready legacy.
- Автоматический retry/backoff (`retrying→queued`), recovery/lease sweep, повторная доставка Celery, zombie lease и startup reconciliation **не являются допуском**: каждый attempt проходит Gate 1/2/3 под `J FOR UPDATE` → `A FOR UPDATE` текущей попытки; blocked при действующем lease/current A → `failed` `release_blocked` без дальнейших retry/outputs; stale/expired/другой attempt → Case B no-op без изменения job/attempts; дубль сообщения — атомарный захват `WHERE status='queued'`/no-op; zombie/старый Worker с истёкшим token/старым attempt_no не проходит Gate 2/3/promote и не меняет A новой попытки. Heartbeat не продлевает истёкший lease и не использует `jobs.lease_token`: под J→A обновляет только lease-поля jobs условным UPDATE с EXISTS на текущую A (SQL — TASK_QUEUE §4), проверяя `a.lease_token`/`a.worker_id`/`a.finished_at IS NULL`/`lease_expires_at > clock_timestamp()`; Recovery/lease sweep берёт J→A, ждёт короткий J/A lock Gate 2/3, перечитывает lease/A и закрывает A при worker_lost. Gate 2 locks (`J/A/F/X/H/O`) удерживаются только до open fd/hardlink, не на copy/конвертацию.
- Ручной `POST /jobs/{id}/retry`: под locks проверить все `job_inputs`; blocked → 409 `release_blocked` без изменения статуса/attempts/outbox; незаблокированный retry снова проходит Gate 1/2/3.
- Уже созданные до миграции 0004/0005 `queued`/`validating`/`retrying`/`processing` задания: legacy `ready` стал `scan_history_verified=false` → при следующем Gate/attempt `failed` `release_blocked` без чтения/публикации; применение миграции — только stop-the-world §19.3 architecture/UPDATE_MANAGEMENT §4.1 (maintenance+ingress + принудительный DB ACL fence: REVOKE INSERT/UPDATE/DELETE/TRUNCATE и column-level DML у `app_rw`, sequence write, проверка `has_*`=false и ownership/членства; `default_transaction_read_only` только дополнительный предохранитель; остановка всех старых API/tusd/hooks/workers/scanner/recovery/preview, quiescence, migration под `LOCK TABLE files, folders IN ACCESS EXCLUSIVE`, повторный ACL-revoke включая новые объекты, count/`true=0`, rollout новой версии в paused readiness-only с `app_rw` SELECT-only, readiness, точное восстановление ACL, resume; старая версия с write не запускается, rollback — §6.1); in-flight zombie не promote; уже опубликованные outputs не пересчитываются. Полная политика — `docs/architecture/STAGE_5_4_FILE_MANAGER_ARCHITECTURE.md` §19.3/§21.5/§21.6/§23, TASK_QUEUE.md §3.1/§3.2/§6/§14.

### 4.7 Converters / Plugins

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/converters` | Матрица capabilities: `{items:[{plugin, version, status, health, input_formats[], output_formats[], pairs:[{from,to,profiles[]}], resource_class}]}` |
| GET | `/converters/{name}` | Детали конвертера |
| GET | `/plugins` | (admin) Установленные плагины + версии |
| GET | `/plugins/{name}` | (admin) Манифест, версии, health |
| POST | `/plugins` | (admin) Установка: multipart package или `{source_url, sha256}`; статус installed (не активен) |
| POST | `/plugins/{name}/activate` | (admin) `{version}`; canary-проверка перед активацией |
| POST | `/plugins/{name}/disable` | (admin) |
| POST | `/plugins/{name}/update` | (admin) staged: `{version, sha256}` → verify → approve → canary → activate |
| GET | `/plugins/{name}/versions` | (admin) История версий для rollback |
| DELETE | `/plugins/{name}` | (admin) Удаление (только disabled; данные пользователей не затрагиваются) |

### 4.8 Events / Realtime

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/events` | История: `after_seq, type, aggregate_type, aggregate_id, limit`. user — свои; admin — + system |
| GET | `/events/stream` | SSE: `?ticket=<ws_ticket>&after_seq=`; `text/event-stream` |
| WS | `/api/v1/ws?ticket=` | Основной realtime-транспорт (§6) |

### 4.9 Notifications

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/notifications` | `unread, type, cursor`; ответ включает `unread_count` |
| POST | `/notifications/{id}/read` | Прочитано |
| POST | `/notifications/read-all` | Всё прочитано |
| GET/PATCH | `/notifications/preferences` | `{channels:{in_app:true}, types:{job_done:true,...}}` |

### 4.10 System / Settings / Audit / Backups (admin где указано)

| Метод | Путь | Описание |
|-------|------|----------|
| GET | `/system/overview` | Здоровье сервисов, версии, uptime, глубины очередей, статус бэкапа/обновлений |
| GET | `/system/resources` | Текущий snapshot: обнаруженные ресурсы хоста / доступные платформе / динамический бюджет / фактическое потребление / защитные потолки; CPU/RAM/disk/PSI; режим; effective concurrency по семействам; admission-состояние и причина ограничения запуска; degraded_observability/neighbor_isolation flags |
| GET | `/system/resources/history` | `from, to, bucket=raw\|hourly` |
| GET | `/system/health` | Публичный минимальный `{status:"ok"\|"degraded"}` (через Caddy) |
| GET | `/settings` | (admin) Несекретные настройки |
| PATCH | `/settings` | (admin) `{key:value,...}` — валидация, аудит, событие `system.settings_changed` |
| GET | `/audit` | (admin) `actor_id, action, target_type, from, to, cursor` |
| GET | `/backups` | (admin) Список + статус верификации |
| POST | `/backups` | (admin) `{kind:"manual"}` → 202 job |
| POST | `/backups/{id}/verify` | (admin) Проверка checksums → 202 job |
| POST | `/backups/{id}/restore-plan` | (admin) Dry-run план восстановления; само восстановление — CLI runbook (BACKUP_RESTORE.md §6), не через HTTP |
| POST | `/system/maintenance/gc` | (admin) → 202 job |
| POST | `/system/maintenance/integrity-audit` | (admin) → 202 job |
| POST | `/system/maintenance/reconcile` | (admin) → 202 job |

Внутренние (не через Caddy): `/healthz` (liveness), `/readyz` (readiness: PG+Redis+FS), `/metrics` (Prometheus, только docker-сеть).

## 5. Примеры

### 5.1 Download с Range

```
GET /api/v1/files/0b9c.../download
Authorization: Bearer eyJ...
Range: bytes=1048576-2097151
If-Range: "9f2c...sha256"

HTTP/1.1 206 Partial Content
Content-Range: bytes 1048576-2097151/734003200
Content-Length: 1048576
Accept-Ranges: bytes
ETag: "9f2c...sha256"
Content-Type: application/pdf
Content-Disposition: attachment; filename="report.pdf"
```

### 5.2 Отказ Admission

```
HTTP/1.1 503 Service Unavailable
Retry-After: 60
{"error":{"code":"admission_rejected","message":"Очередь OCR перегружена","details":{"family":"ocr","running":1,"limit":1,"psi_mem_full":12.4},"request_id":"..."}}
```

## 6. WebSocket протокол

Подключение: `wss://<host>/api/v1/ws?ticket=<one-time>`. Ticket одноразовый (30 с); при reconnect клиент получает новый через `/auth/ws-ticket`.

Сообщения сервера:

```json
{"type":"hello","user_id":"uuid","role":"admin","last_seq":12345,"channels":["jobs","files","notifications","system"]}
{"type":"event","event":{"id":"uuid","seq":12346,"type":"job.status_changed","schema_version":1,"ts":"...","aggregate":{"type":"job","id":"uuid"},"user_id":"uuid","payload":{"status":"processing","progress":10,"stage":"convert"}}}
{"type":"pong"}
{"type":"error","code":"forbidden_channel","message":"..."}
```

Сообщения клиента:

```json
{"type":"subscribe","channels":["jobs","files","notifications"]}
{"type":"catch_up","after_seq":12340}
{"type":"ping"}
```

Правила:

- Канал `system` — только admin. Подписка на чужие сущности невозможна (фильтрация по user_id на сервере).
- Heartbeat: серверный ping каждые 30 с; клиент отвечает pong; отсутствие pong 90 с → закрытие.
- Доставка at-least-once; клиент дедуплицирует по `event.id`; разрыв `seq` → `catch_up` или REST `/events?after_seq=`.
- Close codes: 4001 invalid ticket, 4002 expired/used ticket, 4003 forbidden channel, 1001 server shutdown.
- WS не является источником истины: актуальное состояние сущностей клиент читает REST (TanStack Query), события лишь инвалидируют кэш.

## 7. SSE (резервный транспорт)

`GET /api/v1/events/stream?ticket=<...>&after_seq=<...>`

```
retry: 3000
id: 12346
event: message
data: {"id":"uuid","seq":12346,"type":"job.status_changed",...}
```

Тот же конверт, что WS. EventSource не умеет заголовки → ticket в query (одноразовый, короткоживущий; в access-логах Caddy ticket маскируется). Автоматический reconnect с `Last-Event-ID` → сервер догоняет из истории. Клиентская стратегия: WS → (обрыв/недоступен) SSE → polling REST (интервал 10–30 с).

## 8. Таксономия событий

Конверт: `{id, seq, type, schema_version, ts, aggregate:{type,id}, user_id, payload}`.

| type | aggregate | payload (ключевое) | Канал |
|------|-----------|--------------------|-------|
| `upload.finished` | file | upload_id, sha256, size | user |
| `file.created` / `file.scanned` / `file.updated` / `file.moved` / `file.trashed` / `file.restored` / `file.purged` | file | status/scan_status/changed fields; см. уточнения 5.4 | user |
| `folder.created` / `folder.updated` / `folder.moved` / `folder.trashed` / `folder.restored` / `folder.purged` | folder | name/parent/trash_batch_id/cascade контекст | user |
| `job.created` | job | type, family, priority | user |
| `job.status_changed` | job | from, to, stage, error? | user |
| `job.progress` | job | progress, stage | user (throttle ≤1/с) |
| `job.succeeded` / `job.failed` / `job.cancelled` / `job.retrying` | job | outputs[], quality_verdict, error, attempt | user |
| `batch.progress` / `batch.completed` | job(parent) | total, done, failed, cancelled | user |
| `notification.created` | notification | id, type, severity, title | user |
| `plugin.installed` / `activated` / `disabled` / `updated` / `health_changed` | plugin | name, version, status | admin |
| `system.resource_alert` / `system.settings_changed` / `system.maintenance` | system | metric, value, threshold / keys | admin |
| `backup.started` / `completed` / `failed` / `verified` | backup | backup_id, kind, size, error | admin |

Примечание Stage 5.4 (D-048): внутренние технические события сканирования (`file.scan` — сигнал scan pipeline; `file.ready` / `file.quarantined` / `file.scan_failed` — технические исходы scan) сохраняются для внутренней оркестрации этапов 4/6/7 и не входят в публичную ленту/таксономию выше; `file.created` — новое публичное событие Stage 5.4 (в текущем коде отсутствует; не internal), `file.updated` не эмитится для scan/rescan, `file.scanned` — публичный результат сканирования; публичные события эмитятся в тех же транзакциях. Публичный `file.purged` — имя purge-события (ранее упоминавшееся `file.deleted` не используется; см. архитектурную спецификацию 5.4). **Текущая схема `events` не имеет поля категории/видимости/канала; разделение через allowlist имён — неформальное соглашение, не реализованный механизм.** До публикации во внешнюю ленту/WS/SSE этап 7 обязан принять явное проектное решение (типизированный `event_class`/`visibility` с миграцией этапа 7 либо отдельный internal-поток/таблица); до его реализации публичный контракт не строится на allowlist имён. Подробно — архитектурная спецификация §16.2.

Auth-события (login success/fail, lockout, reuse detection) пишутся в audit_log; пользователю уходит только notification при подозрительной активности. `job.progress` троттлинг: не чаще 1/с на задачу (relay coalescing).

## 9. OpenAPI и совместимость

- FastAPI генерирует `/api/v1/openapi.json`; схемы pydantic — источник типов; frontend-клиент генерируется `openapi-typescript` (D-009).
- Contract-тесты (этап 5+): каждый эндпоинт проверяется на соответствие схеме (status codes, envelope, пагинация, authz-матрица).
- Аддитивные изменения (новые поля/эндпоинты) — minor; удаление/изменение semantics — только `/api/v2` с периодом сосуществования и заголовком `Sunset` на устаревших маршрутах.
- Все breaking-изменения контракта требуют ADR в DECISIONS.md.
