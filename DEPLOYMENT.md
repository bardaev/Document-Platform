# DEPLOYMENT.md — Развёртывание

Версия: 1.2 (ЭТАП 0, уточнения 2026-12-14; этап 1 реализован 2026-12-14). Инфраструктура создаётся на этапах 1 и 22; конфигурации §1–10 — **целевые спецификации**; фактическая инфраструктура этапа 1 и команды — **§11**. Принцип: единственный публичный вход — Caddy; всё остальное изолировано. Целевой TLS-режим — public+ACME (Q-001); ClamAV включён (Q-006); offsite-бэкап обязателен (Q-005/D-041).

---

## 1. Требования к хосту

| Параметр | Минимум | Рекомендация (целевая конфигурация / ориентир) |
|----------|---------|-------------------------------|
| ОС | Linux x86_64, ядро ≥ 5.13 | Debian 12 / Ubuntu 24.04 LTS |
| cgroups | **v2 unified** (`systemd.unified_cgroup_hierarchy=1`) | v2 + delegation для per-task изоляции |
| CPU | 4 ядра | 8 ядер / 16 потоков (предварительно; фактические — при развёртывании, Q-007) |
| RAM | любая (адаптивная модель, D-042) | авто-обнаружение окружения; 64 GB — лишь исторический тестовый ориентир (RESOURCE_MANAGEMENT.md §10), не обязательная конфигурация |
| Disk (хранилище) | 100 GB SSD | отдельный том SSD/NVMe под `/srv/document-platform`, ext4/XFS |
| Disk (бэкапы) | отдельный том/раздел | ≥ 2× объём objects; **отдельный физический диск/NAS для уровня 2 + удалённое хранилище для уровня 3 (обязательно, D-041)** |
| Docker | Engine ≥ 24, Compose v2 | актуальные стабильные, пиннинг |
| Сеть | LAN-доступ | статический IP/домен для public-режима; VPN; интернет |

Проверки готовности хоста (этап 1): `stat -fc %T /sys/fs/cgroup` = cgroup2fs; `docker info` (cgroup v2, driver); `nproc`; `free -h`; `df -h /srv`. Фактические CPU/RAM фиксируются при развёртывании и используются для подбора лимитов (Q-007/D-040).

## 2. Подготовка хоста

1. Сервисный пользователь/группа `document-platform` (uid/gid 10001).
2. Каталоги: `/srv/document-platform/{staging/uploads,objects,quarantine,trash,metadata,work,backups,logs}`; владелец 10001:10001; права 0750 (backups 0700).
3. Отдельный том для backups (уровень 1); отдельный физический диск/NAS-монтирование для уровня 2 (BACKUP_RESTORE.md §1); LUKS-шифрование томов — опционально на уровне ОС. Удалённое хранилище уровня 3 настраивается при развёртывании.
4. Firewall: публичны только 80/443. Внимание: Docker-публикация портов обходит ufw — ограничивать через цепочку DOCKER-USER или не публиковать лишнее (в compose публикуется только caddy).
5. sysctl: `fs.inotify.max_user_watches` (для dev), `vm.swappiness=10`; swap 4–8 GB как буфер.
6. Время: NTP синхронизация (JWT/WAL/аудит зависят от времени).
7. Каталог деплоя: `/opt/document-platform/deploy` (compose, Caddyfile, secrets).

## 3. Compose-топология

**Этап 1 (фактически):** рабочие файлы — `deploy/compose/compose.yml` + `compose.dev.yml` / `compose.test.yml` (§11). Ядро этапа 1: caddy, api (каркас), postgres, redis. Сервисы tusd (этап 4), workers/scheduler (этап 6), clamav (этапы 3/20), onlyoffice/otel-collector (optional, этапы 17/20) **отложены до своих этапов** и не создаются как фиктивные сервисы; Worker-образ этапа 1 собирается и проверяется, но не запускается как сервис. Открытый вопрос для этапа 3/20: clamav в целевой топологии находится в internal-сети без egress — путь обновления баз freshclam (предзагрузка/отдельное сетевое исключение) требует решения на своём этапе; молча не изменяется.

Сети: `edge` (caddy ↔ api ↔ tusd), `internal` (все сервисы; без выхода наружу для worker-конвертеров). Публикуется только `caddy: 80:80, 443:443`.

Тома: bind `/srv/document-platform/*` по матрице доступа STORAGE.md §1; `postgres_data` — named volume; `redis_data` — named volume (AOF); `plugin_store` — не нужен (пакеты-объекты в objects).

Профили compose: `default` (ядро **+ clamav** — целевой обязательный компонент), `optional` (onlyoffice, otel-collector). veraPDF — CLI/JRE в worker-образе (не отдельный контейнер); restic — в maintenance-образе (offsite-задача, не контейнер).

Иллюстративный фрагмент (полный файл — этап 1/22):

```yaml
services:
  caddy:
    image: caddy:2.8-alpine@sha256:<digest>
    ports: ["80:80", "443:443"]
    volumes:
      - ./Caddyfile:/etc/caddy/Caddyfile:ro
      - caddy_data:/data
      - ../frontend/dist:/srv/www:ro
    networks: [edge]
    depends_on: {api: {condition: service_healthy}}

  api:
    image: document-platform/api:${VERSION}@sha256:<digest>
    command: uvicorn app.main:app --host 0.0.0.0 --port 8000 --workers 2
    env_file: [secrets/app.env]
    environment:
      STORAGE_ROOT: /srv/document-platform
      DATABASE_URL: postgresql+psycopg://app_rw:${POSTGRES_PASSWORD}@postgres:5432/document_platform
      REDIS_URL: redis://:${REDIS_PASSWORD}@redis:6379/0
    volumes:
      - /srv/document-platform/objects:/srv/document-platform/objects:ro
      - /srv/document-platform/quarantine:/srv/document-platform/quarantine
      - /srv/document-platform/metadata:/srv/document-platform/metadata
      - /srv/document-platform/logs:/srv/document-platform/logs
    healthcheck:
      test: ["CMD", "python", "-m", "app.cli", "readyz"]
      interval: 15s
      timeout: 5s
      retries: 5
    deploy: {resources: {limits: {memory: 2G, cpus: "2.0"}}}
    security_opt: ["no-new-privileges:true"]
    cap_drop: ["ALL"]
    networks: [edge, internal]

  tusd:   # этап 4 реализован (D-044): фактические флаги tusd 2.5
    image: tusproject/tusd:v2.5@sha256:dd944d113275f4cfff075204719e6b5950720c1ed48ff54a4945b99bc751ac44
    command: >
      -base-path=/files/tus/ -upload-dir=/srv/document-platform/staging/uploads
      -hooks-http=http://api:8000/internal/tus
      -hooks-enabled-events=pre-create,post-receive,pre-finish,post-finish,post-terminate
      -hooks-http-forward-headers=Authorization,X-Internal-Token
      -hooks-http-retry=3 -hooks-http-backoff=1s -progress-hooks-interval=5s
      -behind-proxy -max-size=5368709120 -network-timeout=60s
    # ВАЖНО (D-044): флага -timeout у tusd нет; TTL сессии 24 ч — серверный
    # (upload_sessions.expires_at + cleanup). -network-timeout — только мёртвые
    # соединения. Критический handoff — синхронный pre-finish (post-finish async).
    # X-Internal-Token инжектирует Caddy (derived secret env-file caddy.env).
    user: "${DP_TUSD_UID:-10001}:${DP_TUSD_GID:-10001}"   # = владелец staging/uploads
    volumes:
      - /srv/document-platform/staging/uploads:/srv/document-platform/staging/uploads
    deploy: {resources: {limits: {memory: 512M}}}
    networks: [edge, internal]   # публичного порта нет

  worker-office:
    image: document-platform/worker:${VERSION}@sha256:<digest>   # включает LibreOffice + veraPDF(JRE) + restic(maintenance)
    command: celery -A workers.celery_app worker -Q office --prefetch-multiplier=1 -n office@%h   # concurrency регулируется динамически (D-042)
    env_file: [secrets/app.env]
    volumes:
      - /srv/document-platform/objects:/srv/document-platform/objects:ro
      - /srv/document-platform/work:/srv/document-platform/work
      - /srv/document-platform/metadata:/srv/document-platform/metadata
    deploy: {resources: {limits: {memory: 9.5G, cpus: "4.0", pids: 512}}}   # пример защитного потолка (ориентир D-040), не фиксированный бюджет; реальный ceiling — admin/окружение (D-042)
    cgroup: private
    read_only: true
    security_opt: ["no-new-privileges:true"]
    cap_drop: ["ALL"]
    networks: [internal]

  # worker-pdf (5G/4), worker-ocr (7.5G/4), worker-image (4.5G/4), worker-text (2.5G/2),
  # worker-maintenance (1.5G/1, включает restic) — пример защитных потолков (ориентиры D-040), не фиксированные бюджеты.
  # Concurrency регулируется динамически (D-042); реальные ceilings — admin/окружение; учёт veraPDF/restic — RESOURCE_MANAGEMENT.md §3/§6.

  scheduler:
    image: document-platform/worker:${VERSION}@sha256:<digest>
    command: celery -A workers.celery_app beat --loglevel=info
    deploy: {resources: {limits: {memory: 256M}}}
    networks: [internal]

  postgres:
    image: postgres:17-alpine@sha256:<digest>
    environment:
      POSTGRES_PASSWORD_FILE: /run/secrets/pg_password
    command: >
      postgres -c archive_mode=on -c archive_timeout=300
      -c archive_command='test ! -f /srv/document-platform/backups/wal/%f && cp %p /srv/document-platform/backups/wal/%f'
      -c shared_buffers=1GB -c synchronous_commit=on -c full_page_writes=on
    volumes:
      - postgres_data:/var/lib/postgresql/data
      - /srv/document-platform/backups/wal:/srv/document-platform/backups/wal
      - ./secrets/pg_password:/run/secrets/pg_password:ro
    deploy: {resources: {limits: {memory: 4G}}}
    networks: [internal]   # порт НЕ публикуется

  redis:
    image: redis:7-alpine@sha256:<digest>
    command: redis-server --requirepass ${REDIS_PASSWORD} --appendonly yes --appendfsync everysec --maxmemory 768mb --maxmemory-policy noeviction
    volumes: [redis_data:/data]
    deploy: {resources: {limits: {memory: 1G}}}
    networks: [internal]   # порт НЕ публикуется

  clamav:      # ЦЕЛЕВОЙ компонент (required fail-closed, D-017), включён по умолчанию
    image: clamav/clamav:1.3@sha256:<digest>
    deploy: {resources: {limits: {memory: 2G}}}
    networks: [internal]

  onlyoffice:  # profiles: [optional] — выключен до подтверждения лицензии (Q-003)
    image: onlyoffice/documentserver:8.1@sha256:<digest>
    deploy: {resources: {limits: {memory: 4G}}}
    networks: [internal]

  # otel-collector: profiles: [optional], memory 512M

networks:
  edge: {}
  internal: {internal: true}

volumes:
  postgres_data: {}
  redis_data: {}
  caddy_data: {}
```

Примечания: `internal: true` у сети internal запрещает внешний доступ контейнерам (worker-конвертеры без интернета); ONLYOFFICE-адаптеру нужен внутренний доступ — он в internal; offsite-restic ходит в удалённое хранилище через maintenance-задачу с явным сетевым исключением (только хост хранилища, D-041). Образы пиннятся digest; секреты — файлами, не в compose-переменных окружения репозитория.

## 4. Caddy: маршрутизация и TLS

| Путь | Upstream | Примечание |
|------|----------|------------|
| `/api/*` | api:8000 | REST + WS upgrade + SSE; таймауты для стримов |
| `/files/tus/*` | tusd:8080 | **`handle` (НЕ `handle_path`): префикс `/files/tus` сохраняется** и совпадает с tusd `-base-path /files/tus/`; hooks внутренними адресами |
| `/internal/*`, `/metrics`, `/healthz`, `/readyz` | **не маршрутизируются** | 404 наружу |
| всё остальное | static `/srv/www` | SPA fallback `try_files → index.html`; immutable-кэш для assets |

Иллюстративный Caddyfile (этап 1/22). HSTS — **только в public-сайте**; LAN/dev без домена запускаются без HSTS:

```
{
    email admin@example.org        # public-режим: ACME-провайдер
}

# Общие маршруты и базовые заголовки (БЕЗ HSTS)
(platform) {
    encode zstd gzip
    header {
        X-Content-Type-Options "nosniff"
        Referrer-Policy "strict-origin-when-cross-origin"
        Permissions-Policy "camera=(), microphone=(), geolocation=()"
        Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self' wss://{host}; font-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        X-Frame-Options "DENY"
        -Server
    }
    @api path /api/*
    handle @api {
        reverse_proxy api:8000 {
            flush_interval -1          # SSE/стримы без буферизации
            transport http { read_timeout 0 }
        }
    }
    # handle, НЕ handle_path: префикс сохраняется = tusd -base-path /files/tus/
    handle /files/tus/* {
        reverse_proxy tusd:8080
    }
    handle {
        root * /srv/www
        @assets path /assets/*
        header @assets Cache-Control "public, max-age=31536000, immutable"
        try_files {path} /index.html
        file_server
    }
    log { output file /srv/document-platform/logs/caddy-access.log { roll_size 50mb roll_keep 5 } }
}

# ЦЕЛЕВОЙ public-режим: домен + ACME, HSTS включён (только здесь)
platform.example.org {
    import platform
    header Strict-Transport-Security "max-age=31536000; includeSubDomains"
}

# LAN/VPN/dev без домена: внутренний CA, БЕЗ HSTS; запуск не блокируется
:443 {
    tls internal
    import platform
    # HSTS намеренно отсутствует
}
```

TLS-режимы (SECURITY.md §3, D-031): **public — целевой** (домен + ACME, HSTS); lan/vpn — доверенные сертификаты (internal CA Caddy или собственный), без HSTS; dev без домена — `tls internal`, без HSTS. Конкретный домен определяется при развёртывании. Query-параметр `ticket` маскируется в access-логах.

## 5. Секреты

| Секрет | Назначение | Генерация |
|--------|------------|-----------|
| POSTGRES_PASSWORD (`pg_password`) | суперпользователь postgres (только bootstrap/обслуживание) | `openssl rand -base64 32` |
| `app_rw_password` | runtime-роль приложения (без DDL, audit append-only) — этап 2 | `openssl rand -base64 32` |
| `app_migrator_password` | роль Alembic/DDL+DML (владелец) — только migration job/оператор; не монтировать в runtime-сервисы (см. §12 prerequisite) | `openssl rand -base64 32` |
| `app_ro_password` | чтение для мониторинга/диагностики — этап 2 | `openssl rand -base64 32` |
| `backup_password` | pg_dump + чтение WAL — этап 2 | `openssl rand -base64 32` |
| REDIS_PASSWORD | Redis requirepass | аналогично: `openssl rand -base64 32` |
| JWT_SECRET | HS256 подпись (≥256 бит), текущий ключ keyring | `openssl rand -base64 48` (ротация — §8) |
| jwt_secret_previous | предыдущий JWT-ключ на grace-период ротации (Compose secret; пустой placeholder допустим) | `cat jwt_secret > jwt_secret_previous` перед ротацией |
| INTERNAL_HOOK_TOKEN | tusd hooks → API | `openssl rand -base64 32` |
| BOOTSTRAP_ADMIN_PASSWORD | первый admin | интерактивно/менеджер паролей |
| RESTIC_PASSWORD / RESTIC_REPOSITORY | offsite-репозиторий (D-041) | `openssl rand -base64 48`; адрес — при развёртывании |
| OFFSITE_SSH_KEY | доступ к удалённому хосту (sftp) | ssh-keygen; вне бэкапов |
| ONLYOFFICE_JWT_SECRET | optional адаптер | по документации ONLYOFFICE |

Хранение: `deploy/secrets/*.env` и файлы секретов, chmod 600, владелец root/10001, **gitignore**; в репозитории только `.env.example` с placeholders. Ротация: JWT — kid grace 15 мин; PG/Redis — окно обслуживания с перезапуском; restic key — по процедуре с перешифровкой; процедура фиксируется в аудит. Секреты в бэкапы не включаются; ключ restic — офлайн-копия в менеджере паролей (BACKUP_RESTORE.md §8).

## 6. Порядок запуска и healthchecks

**Фактический порядок этапа 2 (явные команды, ничего не мигрирует автоматически):**
`make up` (postgres/redis/api/caddy; container-healthcheck api = liveness `/healthz`) → `make db-roles` (bootstrap ролей от администратора БД, идемпотентно) → `make migrate` (Alembic как app_migrator) → `make seed-settings` → `make bootstrap-admin` (первый запуск). Операционная готовность — `/readyz` (реальные PG+FS-проверки; redis/clamd честно `pending` до своих этапов); проверяется `make check-storage` и smoke-тестами. Container-healthcheck api намеренно liveness, а не readyz: схема появляется отдельным шагом оператора, и readiness не может быть контейнерным гейтом до миграций.

Целевой порядок (полная система):

1. `postgres`, `redis` → healthy (pg_isready / redis-cli ping).
2. Миграции: `alembic upgrade head` (CLI, до старта api; в production не auto-migrate на старте).
3. `api` → readyz (PG+Redis+FS+каталоги+clamd).
4. `tusd`, `scheduler`, `workers`, `clamav` → celery inspect ping / process check / clamd ping.
5. `caddy` → TLS + маршруты.
6. Bootstrap-admin (первый запуск), регистрация встроенных плагинов, дефолтные settings (clamav.mode=required).
7. Smoke-чеклист (§9).

Restart policy: `unless-stopped`; healthcheck-зависимости через `depends_on.condition`. Порядок остановки обратный (caddy → workers drain → api → scheduler → tusd → clamav → redis → postgres).

**Особый порядок для migration 0004/0005 File Manager (D-048/D-049-O3):** обычный порядок §6 и rolling-обновление здесь неприменимы. Применять только stop-the-world процедуру `docs/architecture/STAGE_5_4_FILE_MANAGER_ARCHITECTURE.md` §19.3 и `UPDATE_MANAGEMENT.md` §4.1: maintenance + ingress + **принудительный DB ACL write fence** (`REVOKE INSERT/UPDATE/DELETE/TRUNCATE` и column-level DML у `app_rw`, sequence write; `default_transaction_read_only=on` — только дополнительный предохранитель, не fence; проверка `has_*`=false/ownership/членства) → остановка всех старых API-инстансов/tusd/hooks/workers/scanner/scheduler/recovery/preview → quiescence → migration под `LOCK TABLE files, folders IN ACCESS EXCLUSIVE`, повторным ACL-revoke после DDL/грантов включая `trash_batches`, и инвариантом `scan_history_verified=true = 0` → rollout новой версии в paused/readiness-only с `app_rw` SELECT-only (readiness без DML) → readiness всех API/Worker/hooks/scanner → точное восстановление ACL из снимка → возобновление. Partial rollout/ошибка/лишний грант → fence/ACL не снимается; `DEFAULT true` не считается доказательством; старые writer'ы никогда не возобновляются; rollback после commit — только по `UPDATE_MANAGEMENT §6.1`, старая версия с write/обслуживанием не запускается. **Runtime-изоляция:** все runtime-сервисы (API, tusd/hooks, workers, scheduler, scanner, recovery, preview, cleanup, Event Relay) не должны иметь `DP_DB_MIGRATOR_USER`/`DP_DB_MIGRATOR_PASSWORD_FILE`/секрет `app_migrator_password` и не могут подключаться как `app_migrator`; текущий `deploy/compose/compose.yml` (api) содержит такие env/secret — это обязательный preflight-дефект: удалить из runtime и ротировать пароль `app_migrator` до fence, иначе ACL-fence обходится second role; acceptance architecture §21.6.

## 7. Логирование

- Приложение: JSON-логи (request_id/job_id) → stdout + `/srv/document-platform/logs/<service>.log`; ротация 50 MB × 5 (встроенная или logrotate).
- Docker: json-file driver, max-size 50m, max-file 5.
- Caddy access/error: отдельные файлы с ротацией; ticket маскируется.
- OTel (optional): OTLP → collector → внешние системы; Prometheus scrape `/metrics` из внутренней сети; Grafana — опционально внешний (D-024).
- Логи не содержат секретов/паролей/токенов (whitelist полей).

## 8. Операционные процедуры

- **Перезапуск сервиса**: `docker compose restart <svc>`; worker — drain (перестать принимать, дождаться текущих) через maintenance-режим при обновлении. Для migration 0004/0005: maintenance-режим + ingress + принудительный DB ACL write fence (REVOKE DML/column/sequence у `app_rw`, проверка ownership/членства; `default_transaction_read_only` не fence) + остановка всех старых API/tusd/hooks/workers/scanner/recovery/preview обязательны (§6/UPDATE_MANAGEMENT §4.1); runtime не имеет migrator-секрета; rollback — UPDATE_MANAGEMENT §6.1.
- **Ротация JWT (D-045)** — штатная процедура через Compose secrets (без ручных правок контейнеров; оба файла смонтированы в api: `deploy/secrets/jwt_secret` → `/run/secrets/jwt_secret` и `deploy/secrets/jwt_secret_previous` → `/run/secrets/jwt_secret_previous`; пустой placeholder `jwt_secret_previous` создаёт `make secrets-init`, пока `DP_JWT_PREVIOUS_KID` пуст — файл игнорируется):
  1. Скопировать старый ключ в previous: `cat deploy/secrets/jwt_secret > deploy/secrets/jwt_secret_previous`.
  2. Сгенерировать новый текущий ключ: `openssl rand -base64 48 > deploy/secrets/jwt_secret`.
  3. В `.env` задать `DP_JWT_KID=<новый kid>` (например `v2`) и `DP_JWT_PREVIOUS_KID=<старый kid>` (например `v1`). Файлы секретов и переменные передаются в api Compose'ом (секреты — только файлами, значения не логируются).
  4. Пересоздать api: `docker compose --env-file .env -f deploy/compose/compose.yml up -d --force-recreate api` (rolling restart).
  5. Проверить: новые токены выпускаются с `kid=<новый>` (подписаны новым ключом), ранее выданные access JWT принимаются previous-ключом (grace).
  6. Через ≥15 мин (все прежние access истекли): убрать previous из `.env` (`DP_JWT_PREVIOUS_KID=` пусто) и пересоздать api; старые токены теперь отклоняются (401). Файл `deploy/secrets/jwt_secret_previous` можно оставить пустым placeholder'ом (`make secrets-init` не перезаписывает существующий).
  Неизвестный kid → 401; предыдущий kid обязан отличаться от текущего; ошибка конфигурации keyring → fail-closed (auth 503).
- **Обновление сертификатов**: Caddy ACME автоматически (public); internal CA — перевыпуск по инструкции.
- **Бэкап/восстановление**: BACKUP_RESTORE.md (локальный + обязательный offsite); перед обновлением — pre_update набор.
- **Обновление версии**: UPDATE_MANAGEMENT.md §3.
- **Диагностика**: System Overview/Resources; `docker compose logs`; поиск по request_id/job_id в логах; OTel traces.

## 9. Smoke-чеклист после развёртывания

- [ ] `GET /api/v1/system/health` → ok; `/readyz` внутри → ok (включая clamd).
- [ ] Снаружи доступны только 80/443 (сканирование портов хоста).
- [ ] PG/Redis/tusd порты недоступны извне и из edge-сети без авторизации.
- [ ] TLS public+ACME работает; **HSTS присутствует только в public**; LAN/dev без HSTS запускается.
- [ ] Login admin → access/refresh; logout; reuse detection (негативный тест).
- [ ] tus-загрузка тестового файла (путь `/files/tus/` совпадает с base-path) → scan → ready; скачивание с Range.
- [ ] **ClamAV fail-closed**: при остановленном clamd файл остаётся quarantined, конвертация запрещена; после старта — rescan → ready.
- [ ] Конвертация docx→pdf (canary) → succeeded + Quality Report.
- [ ] WS подключается по ticket; событие приходит; SSE fallback работает.
- [ ] Manual backup → verified; local restore drill (scratch); **offsite-набор создан, `restic check` ok**.
- [ ] Логи пишутся, ротируются, без секретов.
- [ ] Adaptive Resource Management виден в System Resources (обнаруженные/доступные/бюджет/фактические/потолки, режим, причина ограничения запуска); isolation_mode зафиксирован; динамический бюджет сходится с фактическим потреблением.

## 10. Production hardening (этап 22)

- Пиннинг digest всех образов; lock-файлы зависимостей; CI-аудит без критических CVE.
- non-root контейнеры, read-only rootfs, cap_drop ALL, no-new-privileges (проверено).
- Firewall/DOCKER-USER: только 80/443; SSH — по ключам, отдельный порт/VPN (вне платформы).
- **HSTS только public**; домен/ACME настроены; LAN/VPN доверенные сертификаты выданы.
- **ClamAV required fail-closed** подтверждён тестом; off запрещён в production-профиле.
- Мониторинг алертов доставляется (notification + optional webhook/email вне v1-ядра).
- **Offsite-бэкап обязателен**: удалённое хранилище настроено, шифрование restic активно, ключ в офлайн-копии; local + offsite restore drill выполнены; RPO/RTO подтверждены.
- Ресурсы хоста/окружения обнаружены (Resource Discovery); protective ceilings/admin limits подобраны под окружение; адаптивное поведение подтверждено нагрузкой (этап 21, D-042).
- Документация оператора: runbook RECOVERY.md §10, BACKUP_RESTORE.md §6, UPDATE_MANAGEMENT.md.
- Секреты ротированы после первого развёртывания; bootstrap-пароль сменён.

## 11. Фактическая инфраструктура этапа 1 (2026-12-14)

### Созданные файлы

| Файл | Назначение |
|------|-----------|
| `deploy/compose/compose.yml` | базовый стек: caddy/api/postgres/redis; сети edge/internal (`internal: true`); только caddy публикует 80/443; healthchecks; `depends_on: service_healthy`; restart `unless-stopped`; секреты — файлами (`secrets:`), не переменными |
| `deploy/compose/compose.dev.yml` | dev-override: uvicorn `--reload` из bind-mount `backend/app`, DEBUG-логи |
| `deploy/compose/compose.test.yml` | test-profile (D-037): проект `document-platform-test`, tmp-корень `/tmp/dp-test-storage`, уменьшенные лимиты, `restart: "no"`. `make test-db` поднимает из него **только postgres/redis/api** — Caddy DB-тестам не нужен, host-порты 80/443 не публикуются (на GitHub runner заняты); полный профиль с Caddy (80/443, dev/LAN-режим) проверяет локальный infra-smoke `make test-infra`; этап 4 добавляет tusd (uid = владелец tmp-storage) |
| `deploy/compose/compose.ci.yml` | CI-override этапа 4: `ports: !reset []` у Caddy (runner занимает 80/443); tus e2e-клиент работает внутри api-контейнера против `http://caddy` |
| `deploy/compose/compose.tus.yml` | tus e2e/load: storage-бинды на disk-backed `/var/tmp/dp-tus-storage` (host `/tmp` может быть tmpfs: записи tusd пошли бы в RAM, charged к cgroup контейнера → OOM при лимите 512 MiB; проверено на dev-хосте) |
| `deploy/Caddyfile` | dev/LAN: HTTP :80 + HTTPS localhost/127.0.0.1 (`tls internal`, `default_sni localhost`), **без HSTS**; security headers; `/healthz`, `/readyz`, `/metrics`, `/internal/*` → 404 наружу; `/api/*` → api:8000 (префикс сохраняется); SPA fallback + immutable-кэш assets |
| `deploy/caddy/routes.caddy` | общий сниппет маршрутов; будущий tus-маршрут зафиксирован комментарием как `handle /files/tus/*` (НЕ `handle_path`, D-004) |
| `deploy/Caddyfile.public.example` | целевой public+ACME шаблон (этап 22): домен из env, **HSTS только здесь** |
| `deploy/scripts/secrets-init.sh` | идемпотентная генерация ЛОКАЛЬНЫХ dev-секретов (openssl rand, chmod 600, не перезаписывает) |
| `deploy/scripts/check-env.sh` | проверка обязательных .env/секретов/dist/storage-root до запуска; сообщения без вывода значений |
| `deploy/scripts/prepare-storage.sh` | идемпотентная подготовка каталогов (§2): dry-run, проверка существующих, не трогает содержимое; системный режим требует root; unprivileged-режим для тестов/dev |
| `deploy/secrets/README.md`, `app.env.example` | шаблоны/правила; реальные секреты gitignored |
| `backend/Dockerfile` | API-образ: python:3.12-slim-bookworm по digest, requirements.lock, uid 10001 |
| `backend/workers/Dockerfile` | Worker-образ: debian:trixie-slim по digest, инструменты с пиннингом (README + манифест) |
| `Makefile`, `.github/workflows/ci.yml`, `.gitignore`, `.env.example`, `README.md` | команды/CI/гигиена |

### Команды (фактические)

```bash
make install && make secrets-init && cp .env.example .env
make storage-init                 # sudo, системный путь /srv/document-platform
make build                        # frontend/dist + api-образ + worker-образ
make up / make ps / make logs / make down
make config-check                 # check-env + compose config -q (dev и test)
make test-infra                   # реальные infra-тесты (Docker)
```

Запуск одной командой после подготовки: `make up` (выполняет `config-check` перед стартом).

### Проверено на этапе 1 (локально)

- `compose up` (dev и test): все 4 сервиса healthy, порядок старта через health-условия.
- Снаружи доступны только 80/443; 5432/6379 закрыты; runtime-publishers только у caddy.
- SPA по http/https; `/healthz`/`/readyz`/`/metrics`/`/internal/*` снаружи 404; `/api/*` проксируется (envelope + request_id); internal `/readyz` честно сообщает `pending_checks` (PG/Redis/FS/clamd ещё не проверяются).
- HSTS отсутствует в dev/LAN; public-шаблон с HSTS подготовлен отдельно.
- Worker: uid 10001, инструменты на месте (манифест), работает при `--network none --cap-drop ALL --security-opt no-new-privileges:true`.
- gitleaks: утечек нет; `.gitignore` покрывает env/секреты/ключи/данные/кэши.

### Ограничения этапа 1 (честно)

- Образы внешних сервисов запиннены digest; **transitive apt-зависимости Worker** не пиннятся поимённо, но зафиксированы в манифесте и сверяются тестом (полная воспроизводимость — через snapshot.debian.org при необходимости, см. `backend/workers/README.md`).
- postgres/redis используют официальные entrypoint с su-exec: `no-new-privileges`/`cap_drop ALL` к ним не применяются (сломали бы drop привилегий); ужесточение — этап 22 (custom images).
- Системная подготовка `/srv/document-platform` требует явного `sudo make storage-init`; в среде без sudo скрипт проверен в безопасном временном каталоге (включая повторный запуск и dry-run).
- ClamAV/tusd/workers/scheduler/onlyoffice/otel-collector не входят в стек этапа 1 (границы этапов); фиктивные сервисы не создаются.
- CI (`.github/workflows/ci.yml`) прогнан на GitHub Actions: success на ветке и на main после merge PR #1 (run 49320476481).

## 12. Фактическая инфраструктура этапа 2 (2026-12-21)

### Создано/изменено

| Компонент | Файлы |
|-----------|-------|
| ORM-схема (22 таблицы, 11 ENUM, единый metadata) | `backend/app/{auth,storage,files,jobs,events,audit,plugins,resources,backup}/models.py`, `backend/app/core/settings_model.py`, `backend/app/models.py`, `backend/app/core/db.py`, `backend/app/core/db_types.py` (pg_lsn) |
| Alembic (один head `0001_initial_schema`) | `backend/alembic.ini`, `backend/migrations/env.py`, `backend/migrations/versions/0001_initial_schema.py` |
| Роли БД (bootstrap от администратора, отдельно от миграций) | `deploy/scripts/db-roles.sh`; гранты — в миграции; default privileges — в bootstrap |
| Подключение/конфигурация | `backend/app/core/config.py` (DP_DB_*), `backend/app/core/secrets.py`, async/sync engines в `core/db.py`; lifecycle пулов в `app/main.py` |
| CLI | `backend/app/cli.py`: `migrate`, `current`, `heads`, `seed-settings`, `bootstrap-admin`, `check-storage` |
| Seed defaults (идемпотентный) | `backend/app/core/settings_defaults.py` (значения из RESOURCE/QUALITY/DATABASE/STORAGE/SECURITY) |
| Argon2id (D-007) | `backend/app/core/passwords.py` (m=65536, t=3, p=4) |
| Проверка каталогов | `backend/app/core/storage_check.py` (наличие/доступность; без изменений ФС) |
| readyz | реальные PostgreSQL (SELECT 1) + filesystem-проверки; redis/clamd — честно pending |
| Compose | api: DP_DB_* + секреты app_rw/app_migrator; postgres: секреты 4 ролей; test-profile: отдельная БД `document_platform_test`, mount `tests/db`, все 4 роли для role-тестов; PostgreSQL по-прежнему без опубликованного порта, internal-сеть. **Stage 5.4 prerequisite (не исправлено в docs-коммите):** runtime api не должен получать `DP_DB_MIGRATOR_USER`/`DP_DB_MIGRATOR_PASSWORD_FILE`/secret `app_migrator_password` — удалить из runtime и ротировать пароль до stop-the-world migration 0004/0005, иначе DB ACL write fence для `app_rw` обходится через `app_migrator`; только migration job/оператор имеет migrator-доступ |
| Секреты | `secrets-init.sh`/`check-env.sh` расширены 4 файлами `*_password`; `.env.example` — DB-параметры |
| Makefile/CI | `db-roles`, `migrate`, `db-current`, `db-heads`, `seed-settings`, `bootstrap-admin`, `check-storage`, `test-db`; CI job `database` (реальный PG17) |

### Команды

```bash
make up              # стек (без миграций!)
make db-roles        # bootstrap ролей от администратора БД (идемпотентно)
make migrate         # alembic upgrade head как app_migrator
make db-current      # текущая ревизия
make db-heads        # heads (должен быть один)
make seed-settings   # идемпотентные defaults
# Пароль admin — в файле deploy/secrets/bootstrap_admin_password (chmod 600, gitignored):
#   openssl rand -base64 24 > deploy/secrets/bootstrap_admin_password
#   chmod 600 deploy/secrets/bootstrap_admin_password
make bootstrap-admin ARGS="--username admin"   # файл монтируется в контейнер как secret
make check-storage   # наличие/доступность каталогов (host-side, полный список)
make test-db         # self-contained: test-стек + роли + миграции + DB-тесты + down
```

Примечания: api монтирует каталоги по матрице доступа STORAGE.md §1 (staging/objects/quarantine/trash/metadata — ro, logs — rw; work/backups в api не монтируются); readiness `filesystem` проверяет api-подмножество, `check-storage` — полный список на хосте. При dev против tmp-корня хранения задайте `DP_STORAGE_ROOT` в `.env` и `DP_API_UID/DP_API_GID` (uid владельца каталогов); системный путь `/srv/document-platform` использует штатный uid 10001.

### Проверено (локально, реальный PostgreSQL 17)

- upgrade на чистой БД; все 22 таблицы + 11 ENUM + partial/unique индексы (включая `NULLS NOT DISTINCT`), циклический FK files→jobs и deferrable FK plugins→plugin_versions созданы через ALTER; один head; downgrade base обратим; повторный upgrade — no-op; данные сохраняются при повторном upgrade на заполненной БД.
- Роли подключением под каждой: app_rw — доменные операции + INSERT audit, но без UPDATE/DELETE audit и без DDL; app_migrator — DDL; app_ro — только чтение; backup — чтение + SELECT последовательностей, без nextval/записи/DDL; ни одна роль не superuser; default privileges на будущие таблицы работают.
- Constraint-тесты реальным SQL: idempotency/sha256/token_hash unique, CHECK, FK RESTRICT/CASCADE, partial unique имён готовых файлов (включая корень), ENUM, deferrable FK.
- seed идемпотентен и не сбрасывает изменённые админом значения; bootstrap-admin идемпотентен, Argon2id-параметры D-007, верификация после создания; секреты не в логах/repr.

### Ограничения (честно)

- «Копия production-данных»: production-БД ещё не существует; проверка выполнена на детерминированном seed-датасете (повторный upgrade сохраняет данные) + полный downgrade/upgrade-цикл. Проверка N-1→N появится с первой реальной миграцией после развёртывания.
- Проверка «upgrade на копии предыдущего состояния» ограничена тем, что ревизия пока одна (`0001`); линейность/один head проверяются alembic-тестом.
- Роль `backup`: права на чтение WAL-архива — файловая система (этап 20), не БД.
- Dev-профиль против tmp-корня хранения требует `DP_API_UID/DP_API_GID` (см. `.env.example`); системный путь `/srv/document-platform` — штатный uid 10001.
