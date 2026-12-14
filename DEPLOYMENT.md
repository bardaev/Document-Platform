# DEPLOYMENT.md — Развёртывание

Версия: 1.0 (ЭТАП 0). Инфраструктура создаётся на этапах 1 и 22; конфигурации ниже — **иллюстративные спецификации**, не рабочие файлы. Принцип: единственный публичный вход — Caddy; всё остальное изолировано.

---

## 1. Требования к хосту

| Параметр | Минимум | Рекомендация (целевой профиль) |
|----------|---------|-------------------------------|
| ОС | Linux x86_64, ядро ≥ 5.13 | Debian 12 / Ubuntu 24.04 LTS |
| cgroups | **v2 unified** (`systemd.unified_cgroup_hierarchy=1`) | v2 + delegation для per-task изоляции |
| CPU | 4 ядра | 8 ядер / 16 потоков |
| RAM | 16 GB (урезанный профиль) | 64 GB (профиль RESOURCE_MANAGEMENT.md §3) |
| Disk (хранилище) | 100 GB SSD | отдельный том SSD/NVMe под `/srv/document-platform`, ext4/XFS |
| Disk (бэкапы) | отдельный том/раздел | ≥ 2× объём objects (retention + hardlinks экономят) |
| Docker | Engine ≥ 24, Compose v2 | актуальные стабильные, пиннинг |
| Сеть | LAN-доступ | статический IP/домен для public-режима; VPN опционально |

Проверки готовности хоста (этап 1): `stat -fc %T /sys/fs/cgroup` = cgroup2fs; `docker info` (cgroup v2, driver); `nproc`; `free -h`; `df -h /srv`.

## 2. Подготовка хоста

1. Сервисный пользователь/группа `document-platform` (uid/gid 10001).
2. Каталоги: `/srv/document-platform/{staging/uploads,objects,quarantine,trash,metadata,work,backups,logs}`; владелец 10001:10001; права 0750 (backups 0700).
3. Отдельный том для backups (рекомендация); LUKS-шифрование томов — опционально на уровне ОС.
4. Firewall: публичны только 80/443. Внимание: Docker-публикация портов обходит ufw — ограничивать через цепочку DOCKER-USER или не публиковать лишнее (в compose публикуется только caddy).
5. sysctl: `fs.inotify.max_user_watches` (для dev), `vm.swappiness=10`; swap 4–8 GB как буфер.
6. Время: NTP синхронизация (JWT/WAL/аудит зависят от времени).
7. Каталог деплоя: `/opt/document-platform/deploy` (compose, Caddyfile, secrets).

## 3. Compose-топология

Сети: `edge` (caddy ↔ api ↔ tusd), `internal` (все сервисы; без выхода наружу для worker-конвертеров). Публикуется только `caddy: 80:80, 443:443`.

Тома: bind `/srv/document-platform/*` по матрице доступа STORAGE.md §1; `postgres_data` — named volume; `redis_data` — named volume (AOF); `plugin_store` — не нужен (пакеты-объекты в objects).

Профили compose: `default` (ядро), `optional` (clamav, onlyoffice, otel-collector).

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

  tusd:
    image: tusproject/tusd:v2.5@sha256:<digest>
    command: >
      -base-path /files/tus/ -upload-dir /srv/document-platform/staging/uploads
      -hooks-http http://api:8000/internal/tus -hooks-http-forward-headers Authorization,X-Internal-Token
      -behind-proxy -max-size 5368709120 -timeout 24h
    volumes:
      - /srv/document-platform/staging/uploads:/srv/document-platform/staging/uploads
    deploy: {resources: {limits: {memory: 512M}}}
    networks: [edge, internal]

  worker-office:
    image: document-platform/worker:${VERSION}@sha256:<digest>
    command: celery -A workers.celery_app worker -Q office -c 2 --prefetch-multiplier=1 -n office@%h
    env_file: [secrets/app.env]
    volumes:
      - /srv/document-platform/objects:/srv/document-platform/objects:ro
      - /srv/document-platform/work:/srv/document-platform/work
      - /srv/document-platform/metadata:/srv/document-platform/metadata
    deploy: {resources: {limits: {memory: 9G, cpus: "4.0", pids: 512}}}
    cgroup: private
    read_only: true
    security_opt: ["no-new-privileges:true"]
    cap_drop: ["ALL"]
    networks: [internal]

  # worker-pdf (4.5G/4, -c 2), worker-ocr (7G/4, -c 1), worker-image (4.5G/4, -c 2),
  # worker-text (2.5G/2, -c 2), worker-maintenance (1G/1, -c 2) — аналогично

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

  clamav:      # profiles: [optional]
    image: clamav/clamav:1.3@sha256:<digest>
    deploy: {resources: {limits: {memory: 2G}}}
    networks: [internal]

  onlyoffice:  # profiles: [optional]
    image: onlyoffice/documentserver:8.1@sha256:<digest>
    deploy: {resources: {limits: {memory: 4G}}}
    networks: [internal]

networks:
  edge: {}
  internal: {internal: true}

volumes:
  postgres_data: {}
  redis_data: {}
  caddy_data: {}
```

Примечания: `internal: true` у сети internal запрещает внешний доступ контейнерам (worker-конвертеры без интернета); ONLYOFFICE-адаптеру нужен внутренний доступ — он в internal. Образы пиннятся digest; секреты — файлами, не в compose-переменных окружения репозитория.

## 4. Caddy: маршрутизация и TLS

| Путь | Upstream | Примечание |
|------|----------|------------|
| `/api/*` | api:8000 | REST + WS upgrade + SSE; таймауты для стримов |
| `/files/tus/*` | tusd:8080 | base-path совпадает; hooks внутренними адресами |
| `/internal/*`, `/metrics`, `/healthz`, `/readyz` | **не маршрутизируются** | 404 наружу |
| всё остальное | static `/srv/www` | SPA fallback `try_files → index.html`; immutable-кэш для assets |

Иллюстративный Caddyfile (этап 1/22):

```
{
    email admin@example.org        # режим public
    # auto_https disable_redirects # режим lan/internal — по настройке
}

platform.example.org {           # или :443 с tls internal для LAN
    encode zstd gzip
    header {
        Strict-Transport-Security "max-age=31536000; includeSubDomains"
        X-Content-Type-Options "nosniff"
        Referrer-Policy "strict-origin-when-cross-origin"
        Permissions-Policy "camera=(), microphone=(), geolocation=()"
        Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; connect-src 'self' wss://platform.example.org; font-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        -Server
    }
    @api path /api/*
    handle @api {
        reverse_proxy api:8000 {
            flush_interval -1          # SSE/стримы без буферизации
            transport http { read_timeout 0 }
        }
    }
    handle_path /files/tus/* {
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
```

TLS-режимы (SECURITY.md §3): public (ACME автоматически), lan (`tls internal` — CA Caddy, инструкция доверия для клиентов), self-signed (свой сертификат). Query-параметр `ticket` маскируется в access-логах.

## 5. Секреты

| Секрет | Назначение | Генерация |
|--------|------------|-----------|
| POSTGRES_PASSWORD | PG app/backup роли | `openssl rand -base64 32` |
| REDIS_PASSWORD | Redis requirepass | аналогично: `openssl rand -base64 32` |
| JWT_SECRET | HS256 подпись (≥256 бит) | `openssl rand -base64 48` |
| INTERNAL_HOOK_TOKEN | tusd hooks → API | `openssl rand -base64 32` |
| BOOTSTRAP_ADMIN_PASSWORD | первый admin | интерактивно/менеджер паролей |
| ONLYOFFICE_JWT_SECRET | optional адаптер | по документации ONLYOFFICE |

Хранение: `deploy/secrets/*.env` и файлы секретов, chmod 600, владелец root/10001, **gitignore**; в репозитории только `.env.example` с placeholders. Ротация: JWT — kid grace 15 мин; PG/Redis — окно обслуживания с перезапуском; процедура фиксируется в аудит. Секреты в бэкапы не включаются (BACKUP_RESTORE.md §8).

## 6. Порядок запуска и healthchecks

1. `postgres`, `redis` → healthy (pg_isready / redis-cli ping).
2. Миграции: `alembic upgrade head` (CLI, до старта api; в production не auto-migrate на старте).
3. `api` → readyz (PG+Redis+FS+каталоги).
4. `tusd`, `scheduler`, `workers` → celery inspect ping / process check.
5. `caddy` → TLS + маршруты.
6. Bootstrap-admin (первый запуск), регистрация встроенных плагинов, дефолтные settings.
7. Smoke-чеклист (§9).

Restart policy: `unless-stopped`; healthcheck-зависимости через `depends_on.condition`. Порядок остановки обратный (caddy → workers drain → api → scheduler → tusd → redis → postgres).

## 7. Логирование

- Приложение: JSON-логи (request_id/job_id) → stdout + `/srv/document-platform/logs/<service>.log`; ротация 50 MB × 5 (встроенная или logrotate).
- Docker: json-file driver, max-size 50m, max-file 5.
- Caddy access/error: отдельные файлы с ротацией; ticket маскируется.
- OTel (optional): OTLP → collector → внешние системы; Prometheus scrape `/metrics` из внутренней сети; Grafana — опционально внешний (D-024).
- Логи не содержат секретов/паролей/токенов (whitelist полей).

## 8. Операционные процедуры

- **Перезапуск сервиса**: `docker compose restart <svc>`; worker — drain (перестать принимать, дождаться текущих) через maintenance-режим при обновлении.
- **Ротация JWT**: добавить новый kid в secrets → rolling restart api → старый kid удалить через 15 мин.
- **Обновление сертификатов**: Caddy ACME автоматически; internal CA — перевыпуск по инструкции.
- **Бэкап/восстановление**: BACKUP_RESTORE.md; перед обновлением — pre_update набор.
- **Обновление версии**: UPDATE_MANAGEMENT.md §3.
- **Диагностика**: System Overview/Resources; `docker compose logs`; поиск по request_id/job_id в логах; OTel traces.

## 9. Smoke-чеклист после развёртывания

- [ ] `GET /api/v1/system/health` → ok; `/readyz` внутри → ok.
- [ ] Снаружи доступны только 80/443 (сканирование портов хоста).
- [ ] PG/Redis/tusd порты недоступны извне и из edge-сети без авторизации.
- [ ] Login admin → access/refresh; logout; reuse detection (негативный тест).
- [ ] tus-загрузка тестового файла → scan → ready; скачивание с Range.
- [ ] Конвертация docx→pdf (canary) → succeeded + Quality Report.
- [ ] WS подключается по ticket; событие приходит; SSE fallback работает.
- [ ] Manual backup → verified; restore drill (scratch).
- [ ] Логи пишутся, ротируются, без секретов.
- [ ] Resource limits видны в System Resources; isolation_mode зафиксирован.

## 10. Production hardening (этап 22)

- Пиннинг digest всех образов; lock-файлы зависимостей; CI-аудит без критических CVE.
- non-root контейнеры, read-only rootfs, cap_drop ALL, no-new-privileges (проверено).
- Firewall/DOCKER-USER: только 80/443; SSH — по ключам, отдельный порт/VPN (вне платформы).
- Мониторинг алертов доставляется (notification + optional webhook/email вне v1-ядра).
- Restore drill выполнен; RPO/RTO подтверждены на тестовых данных.
- Документация оператора: runbook RECOVERY.md §10, BACKUP_RESTORE.md §6, UPDATE_MANAGEMENT.md.
- Секреты ротированы после первого развёртывания; bootstrap-пароль сменён.
