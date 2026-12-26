# SECURITY.md — Безопасность платформы

Версия: 1.1 (ЭТАП 0, уточнения 2026-12-14). Принцип Security-first. Изоляция конвертеров и проверка файлов — FILE_SECURITY.md; ресурсы — RESOURCE_MANAGEMENT.md. Целевой TLS-режим — public (Q-001), ClamAV — required fail-closed (Q-006).

---

## 1. Модель угроз (кратко)

| Угроза | Вектор | Меры |
|--------|--------|------|
| Компрометация учётной записи | перебор пароля, утечка токена | Argon2id, lockout, rotation, reuse detection, короткие access JWT |
| Несанкционированный доступ к данным | IDOR, слабые scope | owner-проверки на каждом запросе, scope API-ключей, 404 вместо 403 для чужих сущностей |
| Вредоносный документ | загрузка → конвертация | карантин до завершения проверок, сигнатуры, **ClamAV required fail-closed**, sandbox без сети, rlimits (FILE_SECURITY.md) |
| Побег из sandbox | exploit конвертера | отдельный процесс/uid, fs-jail, no-new-privileges, cap_drop ALL, cgroups, обновления инструментов |
| DoS/перегрузка | большие файлы, очередь, fork-bomb | Admission, Scheduler, PSI, pids/FSIZE/AS лимиты, rate limiting |
| Перехват трафика | интернет/VPN/LAN | TLS через Caddy (целевой public+ACME), HSTS только public, Secure cookies |
| CSRF/XSS | браузерный клиент | SameSite=Strict, Origin-проверки, CSP, токены не в localStorage |
| Утечка секретов | репозиторий, логи | secrets вне git, маскирование в логах, ротация |
| Потеря/порча данных | сбой, ошибка обновления, потеря сервера | PG-истина, outbox, WAL, локальные + обязательный шифрованный offsite-бэкап, expand/contract (RECOVERY/BACKUP/UPDATE) |
| Прямой доступ к БД/Redis | интернет | порты не публикуются, только внутренняя docker-сеть, пароли |

## 2. Сетевой периметр

- Единственная публичная точка — **Caddy :80/:443**. HTTP→HTTPS редирект.
- PostgreSQL, Redis, tusd, API, Worker, ONLYOFFICE, ClamAV — **без публикуемых портов**, только внутренняя docker-сеть (`internal`). Прямой доступ из интернета невозможен по конфигурации compose (этап 1/22 проверяет тестом).
- Доступ из LAN/VPN/интернета — одинаково через Caddy; VPN (WireGuard/Tailscale и т.п.) — внешний к платформе уровень, платформа работает поверх любой IP-связности.
- Внутренние вызовы (tusd hooks → API) аутентифицируются shared-secret заголовком `X-Internal-Token` (constant-time сравнение) + сетевая изоляция; внутренние пути не маршрутизируются Caddy. **Этап 4 (D-044):** tusd не умеет добавлять статические заголовки к hooks — токен инжектирует Caddy на маршруте `/files/tus/*` (значение доставляется через derived secret env-file `deploy/secrets/caddy.env`, генерируется secrets-init из `internal_hook_token`; механизм env_file как у app.env; клиентское значение перезаписывается); tusd форвардит его через `-hooks-http-forward-headers`. На `/api/*` клиентский `X-Internal-Token` снимается. Проверка Authorization в pre-create выполняется до приёма байтов; user_id берётся только из проверенного токена/ключа, никогда из metadata клиента.
- `/metrics`, `/healthz`, `/readyz` — только внутренняя сеть.

## 3. TLS (Caddy)

**Целевой режим — public** (Q-001 решён, D-031). Режимы (settings deployment):

1. **public (целевой)**: домен + автоматические сертификаты ACME (Let's Encrypt/ZeroSSL) через Caddy; **HSTS включается только здесь** — при корректном домене и валидном сертификате. Конкретный домен определяется при развёртывании (этап 22).
2. **lan/vpn (доверенные сертификаты)**: внутренний CA Caddy (`tls internal`) или собственный доверенный сертификат; клиенты LAN/VPN доверяют CA (инструкция в DEPLOYMENT.md). **HSTS не включается** (нет публичного домена/доверенной цепочки).
3. **dev без домена**: `tls internal`, локальный запуск не блокируется отсутствием домена; HSTS выключен.

Обязательные способы доступа: локальная сеть, VPN, интернет — все через Caddy. Минимум TLS 1.2 (рекомендовано 1.3), современные cipher suites по умолчанию Caddy. Сертификаты/ключи — вне репозитория, права 0600.

**Инвариант HSTS:** заголовок `Strict-Transport-Security` присутствует только в public-сайте с валидным доменом/сертификатом; в LAN/dev/internal-CA конфигурациях он отсутствует (условные примеры — DEPLOYMENT.md §4, §13 ниже).

## 4. Пароли: Argon2id

- Библиотека `argon2-cffi` (D-007). Параметры: **m=65536 KiB (64 MiB), t=3, p=4**, salt 16 B, hash 32 B (encoded string хранится в `users.password_hash`).
- Политика пароля: ≥ 12 символов, верхняя граница 1024 (вход отклоняется до хеширования), проверка по списку утечек не обязательна в v1 (offline personal server), запрет пустых/тривиальных (один повторяющийся символ); смена пароля инвалидирует все refresh-семейства и access JWT (по `password_changed_at`); неверный текущий пароль при смене → `400 validation_error` (D-045).
- Rehash при login, если параметры устарели (прозрачное усиление).
- Пароли никогда не логируются; bootstrap-пароль из env/секрета, не в коде.

## 5. JWT access

- HS256 (D-006): секрет ≥ 256 бит из секрета развёртывания; монолит — один верификатор, асимметрия не нужна в v1; путь к RS/EdDSA при выносе сервисов зафиксирован.
- Claims: `sub`, `role`, `iat`, `exp` (15 мин), `jti` (обязателен, валидный UUID; отсутствие/некорректность → 401), `typ=access`, `kid` (версия ключа).
- Хранение на клиенте: **только в памяти** (не localStorage/sessionStorage) — снижение риска XSS-кражи; после перезагрузки страницы — refresh-flow.
- Ротация секрета (D-045): `DP_JWT_KID` (default `v1`) + `DP_JWT_SECRET_FILE` подписывают новые токены; опциональный предыдущий ключ `DP_JWT_PREVIOUS_KID`/`DP_JWT_PREVIOUS_SECRET_FILE` используется ТОЛЬКО для верификации (grace ≥15 мин). В Compose оба файла — secrets (`jwt_secret`, `jwt_secret_previous`); активность previous управляется `DP_JWT_PREVIOUS_KID` (пустой = неактивен, placeholder-файл игнорируется); процедура — DEPLOYMENT.md §8. `kid` дублируется в JWT header и claims; неизвестный/отсутствующий/несогласованный kid → 401. Алгоритм зафиксирован серверно (HS256), из заголовка токена не берётся. Процедура — DEPLOYMENT.md §8.
- Инвалидация после смены пароля (D-045): токен с `iat < users.password_changed_at` отклоняется; выдача ставит `iat = max(now, ceil(password_changed_at))`, поэтому свежий токен не отвергается (PyJWT future-iat заменён явным правилом).
- Проверка на каждом запросе: подпись, exp, typ, активность пользователя (`is_active`), блокировка (`locked_until`). **D-044:** claim `role` обязателен (только `admin`/`user`) и должен совпадать с текущей ролью пользователя в БД — токен без role или с несовпадающей/устаревшей ролью отклоняется (БД — источник истины).
- **Этап 4 (D-044, minimal auth загрузок):** реализована верификация Bearer JWT (HS256, claims выше) и ApiKey `dpk_` (SHA256-lookup, scope `files:write`/`files:read`, expires/revoked) в `app/auth/service.py`; выпуск токенов до этапа 5 — временный CLI `mint-access-token` (admin-инструмент, токен не логируется). Login/registration/refresh/rotation — этап 5, не реализованы и не имитируются. Отсутствующие секреты → fail-closed 503, анонимные загрузки невозможны.

## 6. Refresh Token Rotation

- Refresh — криптостойкий случайный секрет (256 бит), в БД только SHA256 (`refresh_tokens.token_hash`).
- Cookie `dp_refresh`: HttpOnly, Secure, SameSite=Strict, Path=`/api/v1/auth`, Max-Age 30 дней.
- Flow: `POST /auth/refresh` → старый токен помечается `revoked(rotated)`, выдаётся дочерний в том же `family_id` + новый access.
- **Reuse detection**: предъявление уже ротированного/отозванного токена ⇒ отзыв всего семейства, аудит `auth.refresh_reuse`, уведомление пользователю, требование повторного login.
- Logout / смена пароля / admin-завершение сессии ⇒ отзыв семейства. Истёкшие токены чистит retention.
- CSRF-защита refresh-эндпоинта — §12.
- Конкурентные refresh (D-045): ротация — одна транзакция с `SELECT … FOR UPDATE` строки токена; старый помечается `rotated`, новый (тот же `family_id`, `parent_id`) вставляется и коммитится ДО ответа (ошибка/rollback не выдаёт незафиксированный токен). Два одновременных refresh с одним токеном: ровно один успешен, второй обнаруживает reuse и отзывает семейство — клиент обязан сериализовать refresh-запросы.

## 7. API Keys

- Формат `dpk_<43 url-safe символа>` (256 бит энтропии); в БД — SHA256, префикс для отображения.
- Показ один раз при создании; восстановление невозможно — только пересоздание.
- Scopes: `files:read`, `files:write`, `jobs:read`, `jobs:write`, `notifications:read`, `admin:*` (только admin-пользователь). Проверка scope на каждом эндпоинте; ключ наследует роль владельца, но не может превысить её.
- `expires_at` опционален; отзыв немедленный; `last_used_at` обновляется батчингом (не на каждый запрос).
- Заголовок: `Authorization: ApiKey dpk_...`. Ключи не работают для auth-эндпоинтов управления сессиями.
- Реализация этапа 5.2 (D-046): единая модель авторизации — `Principal {user_id, role, kind: jwt|api_key, scopes, api_key_id}` и декларативный `AccessPolicy` через FastAPI-зависимости (`require_access`: `AuthManagementPrincipal` — только JWT, `FilesReadPrincipal`/`FilesWritePrincipal`, `AdminPrincipal`; `enforce_access` проверяет тип credential, роль и scope; для API-key-доступных эндпоинтов policy обязана объявить хотя бы один scope — fail-closed); роли фиксированы (`admin`/`user`), PostgreSQL — источник истины (JWT с устаревшей role-claim → 401; API key наследует текущую роль владельца; `admin:*` — wildcard только для текущего admin). Владение: `require_owner` (admin только при явном `allow_admin=True`; чужие/несуществующие сущности → 404 `not_found`, IDOR-safe). Ошибки: 401 `unauthorized` с generic-сообщением для невалидного/отозванного/просроченного ключа и неактивного/заблокированного владельца; 403 `forbidden` — недостаточная роль/scope; 404 `not_found` — чужая/несуществующая сущность. Управление ключами (только JWT; API key → 403): владелец видит только свои действующие ключи (не отозванные и не истёкшие; поля контракта §4.1: id, name, key_prefix, scopes, expires_at, last_used_at, created_at; без secret/hash); создание — `dpk_`+43 url-safe символа (256 бит), в БД только SHA256, `key_prefix`=`dpk_`+8, секрет показывается один раз в ответе 201, `name` 1..100 после trim и уникально в пределах владельца (409 `name_conflict`), scopes из разрешённого списка (непустой, дубликаты нормализуются; `admin:*` только admin, иначе 403), `expires_at` timezone-aware и строго в будущем; `DELETE /auth/api-keys/{id}` идемпотентен (204 для собственного существующего, включая отозванный; 404 для чужого/неизвестного; аудит только первого отзыва), отзыв немедленный. Аудит `apikey.create`/`apikey.revoke` — только безопасные метаданные (name, key_prefix, scopes, expires_at), без секрета/хеша/JWT/refresh/cookie/паролей. `last_used_at` обновляется с in-process троттлингом (60 с) и условным SQL UPDATE — безопасно при параллельных запросах и без записи на каждый запрос; tus pre-create использует тот же единый путь `resolve_principal()` (`authenticate` → `enforce_access(FILES_WRITE)` → `touch_api_key_last_used`), поэтому API Key обновляет `last_used_at` и при pre-create, но не при неуспешной аутентификации/недостаточном scope. Имя ключа не может содержать ни одного символа Unicode категории Cc (C0, DEL, C1, включая U+0085/U+009F).

## 7.1 Users Admin (этап 5.3, D-047)

- Все `/api/v1/users*` защищены `AdminPrincipal`: JWT admin или API key с `admin:*`; ключ проверяется по текущей роли владельца в БД (пониженный admin теряет доступ немедленно), обычный user/ключ без `admin:*` → 403, отсутствие credentials → 401.
- Mass assignment запрещён: PATCH принимает только `is_active`, `role`, `quota` (`extra="forbid"`), `id`/`username`/`password_hash`/`failed_attempts`/`locked_until`/`password_changed_at` и прочие внутренние поля не изменяются; пароль при создании проверяется политикой SECURITY §4 и хешируется Argon2id; пароли/хеши/токены не возвращаются в API, логах и аудите.
- Защита последнего активного администратора: операции с `role`/`is_active` сериализуются advisory-lock `users-admin-invariant`, затем строка users блокируется `FOR UPDATE` и инвариант (≥1 активный admin) перепроверяется внутри транзакции; попытка деактивации/понишения последнего → 409 `conflict` и rollback. Неактивные admin не учитываются.
- Деактивация (`DELETE /users/{id}` или `PATCH is_active=false`) не удаляет данные: отзываются все refresh-семейства (`account_disabled`), access JWT отклоняется проверкой активности, API keys деактивированного пользователя получают generic 401; повторная деактивация идемпотентна и не создаёт повторный аудит. `POST /users/{id}/unlock` атомарно сбрасывает `failed_attempts`/`locked_until`, не меняя пароль и `is_active`.
- Per-user quota: `user_quotas.user_bytes` (int ≥ 0, байты; NULL/нет строки = наследование `settings["quota.user_bytes"]`); изменение квоты идёт под тем же per-user advisory-lock, что проверки квоты загрузок, аудит — в той же транзакции.
- Аудит: `user.create`, `user.update`, `user.unlock`, `user.deactivate` (actor admin, target id, только безопасные `changed_fields`/новые значения; без секретов), в одной транзакции с изменением.

## 8. WebSocket / SSE tickets

- `POST /auth/ws-ticket` (авторизован) → одноразовый ticket (256 бит), TTL 30 с.
- Хранение: Redis `SET ticket:<hash> user_id EX 30 NX`; погашение атомарно `GETDEL` (D-006). Эфемерные креденшалы — не критическое долговременное состояние, допустимо в Redis; при потере Redis клиент просто получает новый ticket.
- Подключение `?ticket=`: валидация → привязка user_id/role → hello. Повторное использование → close 4002.
- Ticket маскируется в access-логах Caddy/API (query-параметр `ticket` → `***`).
- Reconnect: новый ticket; права перепроверяются при каждом подключении и подписке на канал.
- Реализация этапа 5.1 (D-045): изолированный `WsTicketStore` на `redis-py` asyncio (только tickets, без общего Redis-менеджера): ключ `ticket:<sha256(ticket)>`, значение — минимальный контекст `{user_id, role}`, `SET … EX 30 NX`; погашение — атомарный `GETDEL` (Redis 7.4); недоступность Redis/таймаут → fail-closed 503 `service_unavailable`; сырой ticket в Redis/логах не хранится.

## 9. Rate Limiting

Redis token-bucket (счётчики эфемерны; при потере Redis лимиты сбрасываются — приемлемо, блокировки перебора при этом в PG). Заголовки `X-RateLimit-*`, `Retry-After`.

| Класс | Лимит (default) | Ключ |
|-------|-----------------|------|
| login | 5/мин | IP + username |
| refresh | 30/мин | family/session |
| ws-ticket | 10/мин | user |
| API общее | 120/мин | principal (user/key) + IP для анонимных |
| upload create | 10/мин | user |
| job/batch create | 30/мин | user |
| download | 4 одновременных стрима | user |
| admin endpoints | 60/мин | principal |
| SSE/WS connect | 10/мин | user |

Превышение → 429 `rate_limited` + Retry-After + аудит при систематическом превышении. Лимиты — settings.

## 10. Защита от перебора паролей

- `users.failed_attempts` (PG — источник истины): после 5 неудач → `locked_until = now + 15 мин × 2^(n-5)`, cap 24 ч.
- Успешный login сбрасывает счётчик. Lockout — аудит `auth.lockout` + уведомление. Обновление счётчика/блокировки — под `SELECT … FOR UPDATE` строки users (конкурентные login не теряют попытки). Попытки во время активной блокировки счётчик не увеличивают (нет бесконечного продления); заблокированный login → `429 rate_limited` + `Retry-After` (D-045, кода `account_locked` в контракте нет).
- Одинаковый ответ и тайминг для «нет пользователя» / «неверный пароль» (без enumerate); константное время проверки (dummy-hash при отсутствии пользователя).
- Admin unlock: `POST /users/{id}/unlock`. Глобальный IP-лимит login (§9) против распределённого перебора.

## 11. CORS

- По умолчанию same-origin (frontend и API на одном хосте через Caddy) — CORS не требуется.
- Для будущих отдельных origin — строгий allowlist в settings (`security.cors.allowed_origins`), methods GET/POST/PATCH/DELETE/OPTIONS, headers Authorization/Content-Type/Idempotency-Key/X-Requested-With, `allow_credentials=true` только для allowlisted origins. Wildcard `*` с credentials запрещён.
- API-ключи (не-браузерные клиенты) CORS не касается.

## 12. CSRF

- Access JWT в заголовке Authorization (не cookie) → классический CSRF к API неприменим.
- Cookie используется только для refresh (Path=/api/v1/auth): защита — **SameSite=Strict** + проверка `Origin/Referer` против allowlist + обязательный кастомный заголовок `X-Requested-With: dp` на refresh/logout/password (простые формы такой заголовок не отправят).
- Login: JSON content-type + Origin-проверка (login CSRF).
- State-changing GET запрещены (кроме безопасных чтений); download — GET, но без side-effects.
- Реализация этапа 5.1 (D-045): refresh/logout/password требуют `X-Requested-With: dp`; Origin/Referer (если присутствует) должен совпадать с Host запроса (same-origin) или `security.cors.allowed_origins` (settings); login требует `Content-Type: application/json` (иначе 415) + Origin-проверка при наличии; cookie `dp_refresh` — HttpOnly, SameSite=Strict, Path=/api/v1/auth, Max-Age 30 дней, Secure управляется `DP_COOKIE_SECURE` (default true; test/dev — false для plain-http).

## 13. Security Headers (Caddy, иллюстративно)

Базовые заголовки применяются во всех режимах; **HSTS добавляется только в public-сайте** (условно, см. DEPLOYMENT.md §4):

```
# базовый набор (все режимы):
header {
  X-Content-Type-Options "nosniff"
  Referrer-Policy "strict-origin-when-cross-origin"
  Permissions-Policy "camera=(), microphone=(), geolocation=()"
  Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self' wss://{host}; font-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
  X-Frame-Options "DENY"
  -Server
}

# ТОЛЬКО public-сайт с валидным доменом/сертификатом:
header Strict-Transport-Security "max-age=31536000; includeSubDomains"
```

- `style-src 'unsafe-inline'` — необходимость MUI/Emotion; компенсация: строгий script-src, отсутствие inline-скриптов.
- Превью файлов (`/files/{id}/preview`): отдельная политика `Content-Disposition: inline` + `Content-Security-Policy: sandbox; default-src 'none'; img-src 'self' data:; style-src 'unsafe-inline'` + рендер в iframe sandbox на клиенте; SVG — только после sanitization (FILE_SECURITY.md).
- CSP отчётности в v1 нет (personal server); нарушение логируется клиентом в консоль.

## 14. Управление секретами

- Секреты: `POSTGRES_PASSWORD`, `REDIS_PASSWORD`, `JWT_SECRET`, `INTERNAL_HOOK_TOKEN`, bootstrap admin password, `RESTIC_PASSWORD`/`RESTIC_REPOSITORY` + SSH-ключ offsite (D-041), (optional) ONLYOFFICE JWT secret.
- Хранение: `deploy/secrets/*.env` (chmod 600, gitignore) или docker secrets; в репозиторий не попадают; `.env.example` — только placeholders. Ключ restic — офлайн-копия в менеджере паролей (вне бэкапов).
- Ротация: JWT (kid grace), PG/Redis пароли (окно обслуживания), API keys (пересоздание), refresh (отзыв семейств), restic key (по процедуре с перешифровкой). Процедура — DEPLOYMENT.md §8.
- Логи: маскирование паролей, токенов, ticket, Authorization; structured logging с whitelist полей.

## 15. Аудит (обязательные события)

auth.login success/fail, auth.lockout, auth.refresh_reuse, password.change, apikey.create/revoke, session.revoke, file.download (батчинг), file.trash/restore/purge, file.move/rename, job.create/cancel/retry, plugin.install/activate/disable/update/uninstall, settings.update, user.create/update/unlock/deactivate, backup.create/verify/restore (включая offsite), update.apply/rollback, admin.denied, scan.blocked.

Запись: actor (user/api_key/system), action, target, result, ip, user_agent, request_id, payload (без секретов). Append-only (DATABASE.md §4). Запрос аудита — admin API.

## 16. Изоляция процессов и контейнеров

- Все контейнеры non-root где возможно; `no-new-privileges:true`, `cap_drop: ALL`, read-only rootfs (rw — только необходимые тома).
- Worker-sandbox: отдельный процесс/uid, fs-jail, без сети (исключение ONLYOFFICE internal), rlimits/cgroups (RESOURCE_MANAGEMENT.md §5–6, PLUGIN_SDK.md §6).
- API не исполняет код плагинов; конвертация не в HTTP-запросе.
- PostgreSQL/Redis: пароли, только внутренняя сеть; Redis `requirepass` + protected-mode; PG `scram-sha-256`.

## 17. Зависимости и образы

- Пиннинг версий образов (digest) и зависимостей (lock-файлы); `latest` в production запрещён.
- CI: `pip-audit` (Python), `npm audit` (frontend) — dev-инструменты безопасности (обоснование в DECISIONS D-025); критические уязвимости блокируют релиз.
- Сканирование образов (trivy — optional dev-инструмент, предложен) на этапе 21/22.
- Обновления инструментов конвертации (Ghostscript, LibreOffice, ImageMagick и т.д.) — через UPDATE_MANAGEMENT.md с backup-first.

## 18. Bootstrap и первый запуск

1. Секреты сгенерированы (`openssl rand`), записаны в secrets.
2. Миграции, каталоги хранилища, права.
3. CLI bootstrap-admin (идемпотентно): первый admin, пароль из секрета/интерактивно; принудительная смена при первом login — рекомендована (settings).
4. Регистрация закрыта; создание пользователей — admin API.
5. Smoke-чеклист безопасности DEPLOYMENT.md §9–10.

## 19. Чеклист приёмки безопасности (этап 21)

- [ ] Порты PG/Redis/tusd/workers не доступны извне (тест сканирования).
- [ ] TLS: целевой public+ACME работает; LAN/VPN доверенные сертификаты работают; dev без домена запускается.
- [ ] **HSTS присутствует только в public-режиме** и отсутствует в LAN/dev/internal-CA (негативный тест заголовка).
- [ ] Argon2id параметры соответствуют; пароли не в логах.
- [ ] Refresh rotation + reuse detection протестированы (включая параллельные запросы).
- [ ] API key scopes: матрица доступа проверена автотестами (IDOR-негативные тесты).
- [ ] WS ticket одноразовый, TTL, маскирование в логах.
- [ ] Rate limits и lockout срабатывают; ответы без enumerate.
- [ ] CORS/CSRF/headers проверены; CSP не ломает UI; preview sandbox.
- [ ] **ClamAV fail-closed**: недоступность/ошибка/недостоверный результат → файл quarantined, конвертация/скачивание запрещены; clean → обработка; угроза → quarantine+событие; повтор после восстановления; off запрещён в production-профиле.
- [ ] Sandbox: попытка выхода за workdir/сеть блокируется и классифицируется.
- [ ] Аудит покрывает §15; append-only права подтверждены.
- [ ] Adaptive Resource Management (D-042): protective per-job/per-worker/platform caps не нарушены ни в одном режиме; neighbor_isolation diagnostics (гарантия защиты соседей только при OS-изоляции, мониторинг ≠ гарантия); fallback при недоступных метриках; Worker без Docker socket; ограничения сторонних сервисов не изменяются.
- [ ] pip-audit/npm audit без критических уязвимостей.

## 20. Планируемые уточнения Stage 5.4 (D-048, File Manager; proposed/open — D-049)

- **Права:** пользователь — только свои файлы/папки; admin НЕ получает автоматически прав изменять/удалять чужие объекты (PATCH/trash/restore/purge/создание/перемещение чужих папок → 404). **Роль `admin` и scope `admin:*` НЕ дают автоматического cross-owner read/download/preview/thumbnail.** Предлагаемое отдельное полномочие `files:read:any` — proposed/open (D-049-O1), требует утверждения владельца; до утверждения admin работает только со своими объектами: `owner_id != self` → 403 `forbidden`, foreign id → 404 `not_found`; `allow_admin=True` для files/folders не используется. Отдельная административная политика `rescan`: `AdminPrincipal` (role admin или API key с `admin:*` и текущей ролью admin), только `quarantined`, любой owner, все admin-операции аудируются (`file.rescan`, `scan.blocked`). Foreign/несуществующий объект для user → 404; `quarantined` owner download/preview → 403 `scan_blocked`.
- **Download:** только `ready AND release_allowed` (`infected_at IS NULL AND scan_history_verified=true`); **ready+`release_blocked` (legacy `scan_history_verified=false` или `infected_at IS NOT NULL`) → 409 `release_blocked` до открытия объекта/Range/304/audit/лимитера**; owner (admin — только свои без утверждённой `files:read:any`); Range/ETag/If-Range/304/416; Content-Disposition/MIME; потоково 8 MiB; audit `file.download` синхронно на каждый GET-стрим (батчинг не вводится — lossless); лимит 4 одновременных стрима/user через Redis Lua slots (`rate_limit.download_concurrent=4`, lease + heartbeat + release; при недоступности Redis fail-open по §9 — эфемерные лимиты сбрасываются).
- **Preview/thumbnail:** только по запросу с кэшем версии генератора; только WebP/`text/plain`; CSP `sandbox`, `X-Content-Type-Options: nosniff`; HTML/SVG/RTF не выдаются (415); те же auth/status-проверки, что download (owner; admin — свои без capability); **только ready+release_allowed; ready+release_blocked → 409 `release_blocked` до генерации/кэша/304; `preview_available=false`; legacy ready не обслуживается.**
- **Rescan:** только admin; только `quarantined` (включая infected); fail-closed; infected/suspicious/error не выдаются. **Постоянный признак `files.infected_at`** выставляется при любом вердикте `infected` и никогда не сбрасывается (clean-rescan/trash/restore/purge/cleanup); **`files.scan_history_verified=false` — для ВСЕХ legacy-строк** (`staged/quarantined/ready/trashed/deleted`; `scan_status='clean'` не доказывает отсутствие прошлого infected; истории сканирований в БД нет) — постоянный fail-closed блок. Если `infected_at IS NOT NULL OR scan_history_verified=false`, ни один последующий rescan (включая многократные/параллельные clean/skipped) не переводит файл в `ready`: status остаётся `quarantined`, report/scan_status могут обновиться (например, `scan_status='clean'`), attach/ref_count не выполняются, download blocked; release — только по отдельному решению владельца D-049-O3. Обычный `quarantined` (новый файл после миграции) с `infected_at IS NULL AND scan_history_verified=true` может стать ready при clean/skipped. Backfill legacy не может доказать отсутствие прошлого infected → fail-closed (`scan_history_verified=false` всем legacy); поля/backfill — migration 0004, требуется отдельное согласование (или 0005, если 0004 уже применена). audit `file.rescan`/`scan.blocked`, публичное событие `file.scanned` (ровно одно на завершённый scan, payload `release_blocked`; `file.updated` не эмитится); без автоматического release.
- **Trash/restore/purge (release-гейт):** `release_blocked = (infected_at IS NOT NULL OR scan_history_verified=false)`; restore файла или folder batch с любым **выбранным** blocked файлом → 409 `release_blocked`, файл остаётся `trashed`, batch **атомарно** без частично восстановленных объектов/частично снятых ограничений (все выбранные rows под `File FOR UPDATE`, rollback всей tx); legacy trashed (даже `scan_status='clean'`, неизвестная история) не восстанавливается; purge разрешён и сохраняет маркеры; deleted невосстановим (410), маркеры сохраняются навсегда; конкурентные restore/rescan/trash/upload-finish не обходят блок (`F` xact + `File FOR UPDATE`, одна tx на проверку и переход). **Folder batch restore выборка:** восстанавливаются только `status='trashed' AND deleted_at IS NULL` объекты своего batch; purged `status='deleted'` и tombstone `deleted_at IS NOT NULL` с сохранённым `trash_batch_id` (и их потомки) пропускаются — не становятся active/ready, не получают ref_count, не очищают исторические маркеры и не блокируют допустимые; tombstone никогда не получает `trashed_at=NULL` (CHECK сохранён).
- **Обработка/конвертация Worker (processing gate, D-049-O3):** `processing_allowed = (status='ready' AND infected_at IS NULL AND scan_history_verified=true)` — запрет download/preview **не** защищает Worker. Обязательны проверки: (1) `POST /jobs`/`POST /batches` — все входы/каждый элемент batch под locks до создания `jobs`/`job_inputs`/outbox; blocked → 409 `release_blocked`, полный rollback (никаких частично созданных заданий); (2) lock order `J(jobs FOR UPDATE, ordered job_id) → A(job_attempts текущая попытка FOR UPDATE, ordered job_id/attempt_no) → F(folder-tree xact) → S→R→X(files)→Q→H→O→G`; **текущая попытка = `SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a`; источник истины `lease_token` — `job_attempts.lease_token` (колонки `jobs.lease_token` нет, миграция не нужна)**; Gate 1 в `validating→processing`, Gate 2 непосредственно перед открытием/чтением входа и Gate 3 в финальной tx promote берут **J первым, затем A текущей попытки**, проверяют под lock `jobs.status`, `a.lease_token`, `a.worker_id`, `a.finished_at IS NULL`, `jobs.lease_owner`, `jobs.lease_expires_at > clock_timestamp()`, затем F/X/H/O и перечитывают актуальные `files`/`objects`; (3) Gate 2 под locks выполняет **только open fd/hardlink** (без copy/read), затем commit/release; Worker/плагин читает только открытый fd/immutable workdir; прямой доступ к `objects/<sha>`/`quarantine` запрещён — только guarded Storage Manager API (`open_job_input`), sandbox видит workdir; после release inode удерживается открытым fd/hardlink даже при purge/GC, Gate 3 всё равно отменяет публикацию при блокировке; (4) **два случая ошибок:** Case A (действующий lease/current A + blocked) → `failed release_blocked` (`retryable=false`), закрытие A, события/outbox в tx, без open/outputs/files/`job_outputs`/ref_count; Case B (lease истёк, `attempt_no`/`lease_token` сменился, A закрыта/нет, status другой) → Worker не меняет `jobs.status/error/attempts/finished_at`, не пишет `job.failed`/события/outbox/audit, не трогает `job_attempts` новой (и никакой) попытки и не перезаписывает результат — rollback/no-op, только свои fd/hardlink/workdir; все UPDATE `job_attempts` адресованы locked current A (`id/attempt_no/lease_token`), старый Worker не может изменить A нового attempt; (5) heartbeat не продлевает истёкший lease и не использует `jobs.lease_token`: под J→A проверяет `a.lease_token`/`a.worker_id`/`a.finished_at IS NULL`/status/lease_owner/`lease_expires_at > clock_timestamp()`, обновляет только lease-поля `jobs` условным UPDATE с EXISTS на текущую A (SQL — TASK_QUEUE §4); retry, автоматический retry/backoff, recovery/lease sweep (ждёт короткий J lock Gate 2/3 и перечитывает lease под lock), повторная доставка Celery, zombie lease, startup reconciliation и уже queued/validating/retrying/processing задания после миграции проходят те же Gate; (6) конкурентные job creation/trash/restore/rescan/purge/upload-finish сериализуются locks; при изменении файла до Gate 2 чтение не начинается, после Gate 2 — Gate 3 отменяет публикацию; (7) маркеры `infected_at`/`scan_history_verified=false` не сбрасываются ни одним из этих путей, clean rescan не разрешает; legacy обрабатывается только после повторной загрузки как новый файл (или отдельного ADR D-049-O5). Детали — architecture §17/§21.3/§21.5/§23, TASK_QUEUE.md §3.1/§3.2.
- **Безопасное применение migration 0004/0005 (stop-the-world, принудительный DB ACL write fence):** обычный rolling deploy/обновление/приём uploads недопустимы; старый API/tusd hook/worker/scanner/cleanup/preview/recovery после backfill может создать `scan_history_verified=true` по DEFAULT или изменить `scan_status` без `infected_at`. Обязательна процедура architecture §19.3/UPDATE_MANAGEMENT §4.1: maintenance+ingress → остановка **всех** старых file-mutating API-инстансов/tusd/hooks/workers/scheduler/scanner/cleanup/preview/recovery → quiescence (нет процессов/сессий/авто-рестарта) → **принудительный DB ACL fence** от имени владельца/DBA: `REVOKE INSERT,UPDATE,DELETE,TRUNCATE ON ALL TABLES... FROM app_rw`, `REVOKE USAGE,SELECT,UPDATE ON ALL SEQUENCES...`, отдельно column-level DML-гранты (`events.UPDATE(published_at)`), `PUBLIC`/наследуемые роли, `EXECUTE` write-`SECURITY DEFINER`; `default_transaction_read_only=on` — только дополнительный предохранитель, **не fence** (сбрасывается сессией); проверить ownership/членство/`has_*`=false, runtime не owner/member `app_migrator`, `SET ROLE app_migrator`/`ALTER ROLE`/`SET SESSION AUTHORIZATION` отклоняются; runtime-сервисы не имеют migrator-секрета (текущее монтирование `app_migrator_password` в compose api — обязательный preflight-дефект: удалить/ротировать); migration под `app_migrator` (только оператор) одной tx: `LOCK TABLE files, folders IN ACCESS EXCLUSIVE MODE` + backfill всех legacy `scan_history_verified=false` + повторный ACL-revoke после DDL/грантов включая `trash_batches`/последовательности + проверка `true=0`/count/`has_*`=false до commit → post-commit verify → rollout новой версии в paused/readiness-only **с `app_rw` SELECT-only** (без lease/consume/upload/scan-записи; readiness не требует DML; запись → `42501`) → readiness всех компонентов → точное восстановление DML-грантов из intended ACL snapshot (доменные таблицы включая `trash_batches`; `audit_log` без UPDATE/DELETE; `events` без DELETE и только column `UPDATE(published_at)`; последовательности; без DDL/ownership/членства) и проверка `has_*` → только затем снятие maintenance/ingress/resume. `DEFAULT true` не является доказательством истории; partial rollout/ошибка/late rogue row/лишний грант → fence/ACL-revoke не снимается; **общий rollback UPDATE_MANAGEMENT §6 неприменим (только §6.1)**: старая версия не запускается с write privileges/обслуживанием; downgrade/restore backup под сохранённым fence — только подготовка к повторному rollout новой версии; никогда не выставлять legacy `true` и не возвращать DML старой версии. Acceptance — architecture §21.6.
- **Аудит/события:** существующие Audit Log/Outbox; публичная таксономия — API_SPEC §8 (`file.created` — новое публичное событие, в текущем коде отсутствует; `file.scanned` — публичный результат сканирования; `file.updated` не эмитится для scan/rescan); внутренние технические `file.scan`/`file.ready`/`file.quarantined`/`file.scan_failed` — только фактически существующие internal-события, вне публичной ленты. **Текущая схема `events` не имеет поля категории/видимости/канала**: разделение internal/public через неформальный allowlist имён не является реализованным механизмом; явная классификация — обязательное проектное решение этапа 7 (типизированный `event_class`/`visibility` + миграция этапа 7 либо отдельный internal-поток/таблица). Подробно — `docs/architecture/STAGE_5_4_FILE_MANAGER_ARCHITECTURE.md` §16.2.
- **Открытые вопросы D-049 (proposed/open, НЕ утверждены; см. DECISIONS D-049 / архитектурный документ §22.1):** O1 — capability `files:read:any`; O2 — безопасное удаление/отбрасывание `quarantined`/`staged` файлов (варианты owner discard / расширение DELETE / admin-операция; **блокирует часть 5.4.2/5.4.4/5.4.5**, НЕ блокирует 5.4.1: owner-only read/download собственных файлов может идти после принятия 5.4.0, migration 0004 в тестовом контуре и решения по deployment storage mounts/Redis limiter; quarantined/staged продолжает блокировать folder trash/purge, download запрещён, перевод в ready для обхода запрещён); O3 — может ли explicit admin rescan ранее infected файла с clean-результатом переводить в ready (до решения — нет; `infected_at` постоянный и не сбрасывается clean-результатом; повторные clean-rescan не сбрасывают); O4 — альтернативная семантика purge активной папки с tombstone-потомками (текущее 409 — сознательное следствие сохранения FK/истории; физическое удаление не в 5.4).
