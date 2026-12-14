# CHANGELOG.md

Все значимые изменения проекта документируются в этом файле.
Формат основан на [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/); проект придерживается [Semantic Versioning](https://semver.org/lang/ru/).

Правила ведения (AGENTS.md): запись добавляется на каждом этапе вместе с реализацией/документацией; изменения требований/архитектуры — со ссылкой на ADR в DECISIONS.md; поддержка форматов отмечается только после golden-тестов.

---

## [Unreleased]

### Planned
- Этап 2: база данных (SQLAlchemy 2, Alembic, роли/права, settings defaults) — после подтверждения этапа 1.
- Этапы 3–22: см. IMPLEMENTATION_PLAN.md.

## [0.1.0] - 2026-12-14

### Added — ЭТАП 1: Репозиторий и инфраструктура (ветка stage/1-repo-infra)
- **Backend-каркас FastAPI** (`backend/app`): фабрика приложения; типизированные Settings (pydantic v2, DP_* env, валидация с понятными ошибками); структурированные JSON-логи (whitelist полей, без секретов); корреляционный `request_id` (UUID) вне всего ASGI-стека — включая 500-ответы; единый error envelope (`code/message/details/request_id`, без внутренних деталей); `/healthz` (liveness) и `/readyz` (readiness: только реализованные проверки; PG/Redis/FS/clamd явно `pending_checks`, не «ok»); OTel-заготовка (traces + OTLP/HTTP + FastAPI instrumentation), отключаемая конфигурацией. Эндпоинты внутренние — через Caddy не маршрутизируются. Бизнес-модулей/БД/auth нет (границы этапа).
- **Тесты backend** (28): health/readyz (включая 503 до startup и честные pending), конфигурация (невалидные значения → понятная ошибка запуска, subprocess-тест), request_id (заголовок, уникальность, корреляция в JSON-логах из handler), error envelope (404/422/500 без утечки деталей), telemetry (disabled/enabled с InMemorySpanExporter), логирование.
- **Frontend-каркас** (`frontend/`): Vite 7 + React 19 + TypeScript 5 strict + MUI 7; MD3-токены из `@material/material-color-utilities` (SchemeTonalSpot, light/dark roles, semantic success/warning, type scale, 4dp spacing, shape, tonal elevation, state layers, motion); единый источник `src/shared/theme/tokens.ts`, хардкод цветов в компонентах отсутствует; i18n ru (`shared/i18n`); Zustand theme mode; react-router 7 (стартовая страница + NotFound); адаптивная стартовая страница с честным статусом «каркас этапа 1»; self-hosted Roboto; ESLint 9 flat + tsc strict; Vitest (9 тестов: контраст токенов ≥4.5, роли, elevation, StartPage, переключение темы, routing); production-сборка с vendor-чанками.
- **Worker-образ** (`backend/workers/`): debian:trixie-slim по digest; LibreOffice 26.8.3.1, Pandoc 3.1.11.1, qpdf 12.2.0, Poppler 25.03.0, MuPDF 1.25.1, OCRmyPDF 17.15.1 (pip venv), Tesseract 5.5.0 (+rus/eng), libvips 8.16.1, ImageMagick 7.1.1-43, Ghostscript 10.05.1, veraPDF 1.30.4 (sha256), OpenJDK 21, restic 0.20.0 (sha256 сверен с SHA256SUMS); uid/gid 10001; самопроверка `worker-tools-check` (JSON-манифест, fail-closed); запечённый манифест + `tools-manifest.expected.json` (375 apt-пакетов зафиксированы); политика пиннинга и ограничения честно задокументированы (transitive apt — в манифесте; snapshot.debian.org — путь полной воспроизводимости). Celery/sandbox не реализованы (этап 6); фиктивного Worker-сервиса нет.
- **Compose dev/test** (`deploy/compose/`): ядро caddy/api/postgres/redis; сети edge/internal (`internal: true`); публикуются только 80/443; healthchecks всех сервисов; `depends_on: service_healthy`; restart unless-stopped; именованные volumes + bind по назначению; секреты — файлами (`secrets:`/env_file), не в compose-переменных; api: read_only + tmpfs + no-new-privileges + cap_drop ALL; образы внешних сервисов по digest (caddy 2.10-alpine, postgres 17-alpine, redis 7.4-alpine). tusd/workers/scheduler/clamav/onlyoffice/otel — отложены до своих этапов (зафиксировано в DEPLOYMENT §3/§11).
- **Caddy**: dev/LAN Caddyfile (HTTP :80 + HTTPS localhost/127.0.0.1 `tls internal`, `default_sni localhost`, без HSTS); общий сниппет маршрутов с security headers (nosniff, CSP, Referrer-Policy, Permissions-Policy, X-Frame-Options DENY, -Server); `/healthz`/`/readyz`/`/metrics`/`/internal/*` → 404 наружу; `/api/*` без strip префикса; SPA fallback + immutable assets; будущий tus-маршрут зафиксирован как `handle` (не `handle_path`, D-004); public+ACME шаблон с HSTS только в public-блоке (этап 22).
- **Секреты/конфигурация**: `.env.example` (placeholders); `deploy/secrets` gitignored (chmod 600); `secrets-init.sh` (идемпотентная генерация dev-секретов); `check-env.sh` (обязательные файлы/переменные до запуска, без вывода значений); `.gitignore` (env/секреты/ключи/сертификаты/данные/кэши/venv/артефакты).
- **Скрипт каталогов** `prepare-storage.sh`: /srv/document-platform/{staging/uploads,objects,quarantine,trash,metadata,work,backups,logs}; пользователь/группа document-platform 10001 (если свободны); владелец 10001:10001, 0750 (backups 0700); идемпотентность; dry-run; существующее содержимое не трогается; смена владельца/прав только после проверки (иначе mismatch-отчёт, exit 2); системный режим требует root; unprivileged-режим для тестов.
- **Makefile**: help/install/lint/format-check/typecheck/test/test-infra/frontend-build/build/build-worker/up/down/ps/logs/config-check/secrets-init/secrets-check/storage-init/clean — все цели выполняют реальные действия.
- **CI** (`.github/workflows/ci.yml`): ruff lint+format, mypy strict, pytest; eslint, tsc strict, vitest, production build; compose config (dev/test), тесты скрипта каталогов/топологии/секретов, gitleaks (пиннингованный образ); кэш pip/npm по lock-файлам; падение обязательных проверок валит pipeline. Integration/contract/migration/golden/E2E/load — не имитируются.
- **Infra-тесты** (`tests/infra/`, 45 тестов): валидность compose обоих профилей; изоляция портов (статическая + runtime publishers + host-проверки); отсутствие docker socket/privileged; health-условия порядка запуска; digest-пиннинг; smoke test-profile (реальный запуск: все сервисы healthy, SPA http/https без HSTS, 404 внутренних эндпоинтов снаружи, envelope+request_id через /api/*, internal readyz, закрытые 5432/6379); Worker (uid 10001, манифест == expected, hardened + network none); скрипт каталогов (tmp: права/идемпотентность/dry-run/конфликты/привилегии); гигиена секретов + gitleaks.

### Verified (фактически выполнено локально)
- backend: ruff ✓, ruff format ✓, mypy strict ✓, pytest 28/28 ✓; frontend: eslint ✓, tsc ✓, vitest 9/9 ✓, production build ✓; infra: 45/45 ✓ (включая реальный compose smoke и gitleaks «no leaks»); make-цели проверены; dev-стек поднят/остановлен, все healthchecks healthy, наружу только 80/443.

### Notes
- Этап 2 не начат. Бизнес-подсистемы (БД/миграции, tus, auth, Job Manager/Celery, Outbox/Events, WS/SSE, Plugin SDK, конвертации, Resource/Monitoring Manager, UI-страницы) не реализованы и не имитируются. Стек, 12 принципов, Modular Monolith, нумерация этапов сохранены; новых обязательных runtime-технологий не введено.
- Ограничения: системный `make storage-init` на хосте не выполнялся (sudo требует пароля) — скрипт проверен в безопасном tmp-каталоге; GitHub CI не запускался (ветка не опубликована) — все проверки CI выполнены локально; порт 8000 на хосте занят сторонним предсуществующим контейнером (не проекта, не изменялся); postgres/redis официальные entrypoint (su-exec) — без no-new-privileges/cap_drop (ужесточение этап 22); transitive apt-зависимости Worker зафиксированы манифестом, не поимёнными пинами.

## [0.0.4] - 2026-12-14

### Fixed — ЭТАП 0: D-042 follow-up 2 (согласование cgroup memory.max / memory.current)
- **RESOURCE_MANAGEMENT.md §3.1:** устранена неоднозначность, при которой лимит окружения брался от родительской cgroup, а current — от дочерней (завышение свободной памяти при sibling-контейнерах). env_headroom теперь = min headroom по всем cgroup применимой цепи (корневая cgroup платформы + предки) с конечным memory.max: `headroom_c = max(0, memory.max_c − memory.current_c)`, лимит и current всегда **одной и той же** cgroup. Вычитать current ребёнка из max родителя запрещено; потребление siblings учитывается через current общего предка. E_limit сохранён как эффективный min конечных лимитов для memory_basis/диагностики, но не используется в формуле как пара с единственным current.
- **Особые случаи:** уровень с memory.max = max/отсутствует исключается из min (остальные защиты действуют); parent memory.current недоступен → child current не подставляется, headroom уровня = 0 (консервативный fallback), запуск новых задач гейтится, degraded_observability, бюджет не увеличивается; несколько уровней предков — min по всем с собственным current каждого; изменение sibling usage — уменьшение/восстановление headroom с гистерезисом; изменение лимитов/топологии предков — re-discovery; контейнер/VM с частично наблюдаемой цепью (cgroupns=private) — host-метрики + консервативный fallback, confidence↓; платформа без единой корневой cgroup (fallback) — сумма current платформенных cgroup, объединение цепей предков.
- **§13 platform ceiling / null=auto:** административный P_limit сопоставляется с P_current собственной cgroup платформы; `resources.ceiling.memory_bytes = null` разрешается в конечный memory.max собственной cgroup платформы, а при неограниченной собственной cgroup platform term пропускается (ограничения предков уже учтены в env_headroom). Подставлять родительский абсолютный лимит как platform ceiling с вычетом только platform current запрещено. per_worker ceilings уточнены как protective caps, не headroom terms бюджета. Ограниченность бюджета сохранена (host-уровень / fallback cap), никогда не ∞.
- **§14/§16:** Discovery выдаёт парные memory.max/memory.current каждого уровня цепи, re-discovery при изменении лимитов/топологии, current обновляется Monitor каждый интервал (включая предков с siblings); Budget Manager считает env_headroom поуровнево без смешения scopes, null разрешается до расчёта.
- **Тестовые сценарии:** RESOURCE §18 расширен до 23 (добавлены 16–23 / A–H): A — родительская cgroup с соседями (16/12 против 12/4 GiB → env_headroom 4 GiB, не 8); B — лимит родителя строже; C — лимит ребёнка строже; D — отсутствует parent current (fallback, degraded_observability); E — несколько уровней предков; F — динамика sibling usage (gating + гистерезис); G — уровень без memory.max; H — platform ceiling null/admin без смешения scopes. TESTING.md §3 (unit таблично), §9 (load sibling pressure), новая §9.1 (таблица A–H), §14; IMPLEMENTATION_PLAN.md этап 21 — счётчик синхронизирован (23 сценария).
- **DECISIONS.md:** уточнение D-042 follow-up 2 оформлено явно (строка «Уточнение (follow-up 2)» + журнал §5); тела и история D-042/D-040 сохранены; 42 ADR без изменений.
- **Проверка двойного учёта:** G вычитается один раз; инфраструктура/активные задачи отдельно не вычитаются (уже в MemAvailable/memory.current); ни одна формула не смешивает лимит родителя с current ребёнка; platform_headroom не смешивает административный ceiling с current другого scope; недоступные метрики не увеличивают бюджет.

### Notes
- Программная реализация, Docker Compose реализация, миграции не создавались; изменены только Markdown-документы; этап 1 не начат. Стек, 12 принципов, API-контракты, Modular Monolith, нумерация 23 этапов, защитные ограничения сохранены; новых обязательных технологий не введено.

## [0.0.3] - 2026-12-14

### Fixed — ЭТАП 0: D-042 follow-up (алгоритм бюджета RAM и остаточные формулировки)
- **RESOURCE_MANAGEMENT.md §3.1 полностью пересмотрен:** устранена концептуальная ошибка прежней формулы (смешение лимита окружения с доступной памятью и повторный вычет инфраструктуры/активных задач). Введены раздельные величины: host_memory_total, host_memory_available, environment_memory_limit, environment_memory_current, platform_memory_limit, platform_memory_current, host_memory_reserve, neighbor_headroom, active_jobs_growth_estimate, new_jobs_budget. Алгоритм: headroom каждого уровня отдельно (host = H_avail − R − N; env = E_limit − E_current; platform = P_limit − P_current), capacity = min применимых конечных headroom, B = max(0, capacity − G). **Двойной учёт запрещён:** инфраструктура/активные задачи уже учтены в MemAvailable/memory.current и отдельно не вычитаются; вычитается только прогноз ещё не наступившего роста работающих задач (G). H_avail и E_limit не сравниваются напрямую как «доступное vs лимит».
- **Особые случаи описаны:** memory.max=max/отсутствие лимита; отсутствие MemAvailable; недоступность части cgroup-метрик; контейнер/VM; более строгие родительские cgroup; memory.high vs memory.max; admin ceiling null; отсутствие статистики задач; изменение лимитов во время работы; перезапуск Resource Budget Manager.
- **Null=auto (§13):** для каждого null-параметра (ceiling.memory_bytes/memory_pct/cpu_quota/cpu_pct/io_weight/pids, per_worker concurrency_cap/memory_max/cpu_quota) определено конкретное auto-поведение или безопасный fallback; добавлен `resources.fallback.min_budget_bytes`; операции с null в формуле запрещены; бюджет никогда не ∞.
- **Защитное поведение:** при недостоверных метриках — консервативный fallback, бюджет не увеличивается, degraded_observability, protective maxima не нарушаются, причина ограничения в UI.
- **RESOURCE §2/§14/§16** согласованы с новым алгоритмом (Discovery выдаёт величины §3.1; Budget Manager не вычитает повторно текущее потребление, разрешает null, консервативный старт при перезапуске).
- **IMPLEMENTATION_PLAN.md этап 21:** удалена смысловая зависимость от «подтверждения фиксированного профиля»; критерии теперь подтверждают корректность динамического бюджета и доступной ёмкости, отсутствие двойного учёта, адаптацию к нагрузке, соблюдение protective ceilings, работу на разных конфигурациях, безопасность при недоступности метрик, восстановление после перегрузки; формулировки «профиль подтверждён/не подтверждён» заменены на подтверждение адаптивной модели и уточнение защитных параметров. Нумерация/последовательность этапов не изменены.
- **PROJECT.md §7/§10/§11:** разделены защитные максимумы задач, стартовые оценки параллельности, динамический бюджет и исторический ориентир D-040; убраны формулировки об обязательном фиксированном профиле; D-040 — исторический ориентир, D-042 — актуальная модель.
- **Сквозная согласованность:** TESTING.md (Load/mixed steady), DECISIONS.md (D-025 locust, явное уточнение D-042 с сохранением истории, журнал), CONVERSION_ENGINE.md (ориентир concurrency), DEPLOYMENT.md (заголовок таблицы) приведены в соответствие; алгоритм RAM един во всех документах; двойного вычета нет; null/недоступные метрики обработаны; старые фиксированные профили не стали обязательными через критерии приёмки.
- **ADR:** D-040 и D-042 не переписаны; уточнение D-042 оформлено явно (строка «Уточнение (follow-up)» + журнал §5); D-025 формулировка согласована. Итого 42 ADR, история сохранена.

### Notes
- Программная реализация, Docker Compose реализация, миграции не создавались; этап 1 не начат; стек, 12 принципов, API-контракты, Modular Monolith, защитные ограничения сохранены.

## [0.0.2] - 2026-12-14

### Changed — ЭТАП 0: ревизия Adaptive Resource Management (D-042)
- **Архитектура управления ресурсами заменена на динамическую адаптивную модель** (D-042): отказ от фиксированного распределения RAM/CPU/concurrency как обязательной основы; авто-обнаружение ресурсов окружения (Resource Discovery), постоянный мониторинг (Resource Monitor), динамический безопасный бюджет (Resource Budget Manager), Dynamic Resource Scheduler (регулирование запуска новых задач — основной механизм адаптации; работающие конвертации не приостанавливаются при обычном росте нагрузки).
- **Три режима:** adaptive (default), performance, conservative — меняют поведение планировщика, не фиксированные профили RAM.
- **Независимость от конфигурации сервера:** 16/32/64 GB не требуют отдельных профилей; исторический профиль 64 GB/8 ядер (D-040) сохранён как тестовый ориентир (RESOURCE_MANAGEMENT.md §10), не обязательная конфигурация и не динамический бюджет.
- **Защитные ограничения сохранены:** три уровня лимитов, cgroups v2, per-job protective maxima (RAM/CPU/timeout/NPROC/FSIZE), per-worker ceilings, platform ceiling, host/disk reserve, pids.max, OOM-изоляция; динамическая модель не позволяет задаче бесконтрольно потреблять память сервера.
- **Защита других приложений («хороший сосед»):** cpu.weight/cpu.max, memory.high/memory.max, io.weight/io.max, pids.max, disk reserve, сетевая изоляция; явная граница гарантии — мониторинг/PSI не гарантируют приоритет соседям, гарантия только при OS-изоляции самих соседей; диагностика neighbor_isolation unverified; запрет изменять cgroups/systemd/Docker/процессы сторонних сервисов без разрешения админа.
- **cgroups v2/Docker:** родительская cgroup платформы с потолком; Docker Compose задаёт защитные потолки, не бюджеты; Compose не распределяет динамически; динамика через собственные дочерние cgroup при делегировании + concurrency-gating (fallback); Worker без Docker socket; варианты A/B/C описаны без изменения Modular Monolith/изоляции (D-001/D-012).
- **Настройки:** концептуальный перечень задания сопоставлен с существующими ключами (resources.mode, resources.ceiling.*, resources.reserve.memory.*, resources.pressure.*, resources.per_job.*, resources.per_worker.*, resources.dynamic_concurrency, resources.monitor_interval_s, resources.recovery_hysteresis_s, resources.manual_pause); устарели resources.profile/фиксированные concurrency/optional_pressure; default не предполагают 64 GB.
- **Статистика/прогноз:** история пиков/p95 RAM, CPU time, disk I/O, длительности, причины Admission, история concurrency/бюджета, OOM; прогноз уточняет оценки, но не отменяет защитные ограничения; при недостатке статистики — консервативная оценка.
- **UI System Resources (FRONTEND §3.9):** обнаруженные/доступные/бюджет/фактические/потолки, нагрузка хоста, pressure, режим, история бюджета, причина ограничения запуска, ручная пауза/восстановление, degraded_observability и neighbor_isolation warnings; Settings → System (FRONTEND §3.7) — режим/ceilings/reserves/thresholds/per_job/per_worker/manual_pause.
- **План:** этап 20a — реализация адаптивного управления; этап 21 — проверка динамического распределения под нагрузкой, защита соседей, pressure CPU/RAM/IO, восстановление после перегрузки (15 сценариев RESOURCE §18); этап 22 — фактический хост обнаруживается, protective ceilings подбираются. Последовательность этапов не изменена.
- **ADR:** добавлен **D-042**; статус **D-040** уточнён (исторический расчётный ориентир, связь с D-042), история не удалена; ссылки D-011/D-014/D-017/D-028/D-039 согласованы; тела ранее принятых ADR сохранены. Итого 42 ADR.
- **Риски:** добавлены R-21 (соседи не изолированы), R-22 (недоступность метрик), R-23 (runtime-resize cgroup недоступен); итого 23 риска.
- Согласованно обновлены: RESOURCE_MANAGEMENT.md (v2.0), DECISIONS.md, PROJECT.md, ARCHITECTURE.md, DEPLOYMENT.md, IMPLEMENTATION_PLAN.md, TESTING.md, FRONTEND.md, AGENTS.md, DATABASE.md, TASK_QUEUE.md, CONVERSION_ENGINE.md, PLUGIN_SDK.md, API_SPECIFICATION.md, RECOVERY.md, CHANGELOG.md.

### Notes
- Программная реализация не создавалась; Docker Compose реализация не создавалась; этап 1 не начат. Стек, 12 принципов, API-контракты, Modular Monolith, изоляция задач, per-job защитные ограничения сохранены. Новых обязательных runtime-зависимостей не введено.

## [0.0.1] - 2026-12-14

### Changed — ЭТАП 0: уточнения по результатам проверки пользователя
- Зафиксированы ответы Q-001…Q-007 (DECISIONS.md §4 переведён в «решённые вопросы»; оставшиеся конкретные значения — параметры развёртывания этапа 22).
- **Q-001 / TLS:** целевой режим public + ACME Caddy; доступ LAN/VPN/интернет обязателен; LAN/VPN — доверенные сертификаты; dev без домена не блокируется. **HSTS включается только в public-режиме** (условные примеры исправлены в DEPLOYMENT.md §4 и SECURITY.md §3/§13; PROJECT.md §7, D-031).
- **tusd routing:** исправлено `handle_path /files/tus/*` → `handle /files/tus/*` (префикс сохраняется и совпадает с tusd `-base-path /files/tus/`); DEPLOYMENT.md §4, D-004.
- **Q-006 / ClamAV:** включён в целевую конфигурацию, режим `required` **fail-closed**; ошибка/недоступность/недостоверный результат не разрешают конвертацию; файл в quarantine до завершения проверок; повтор после восстановления; `off` только dev (запрещён в production); настройка `on_error=allow_with_warning` удалена. Согласованы D-017, FILE_SECURITY.md §1/§6/§7/§10/§11, SECURITY.md §1/§19, RESOURCE_MANAGEMENT.md §7/§9, ARCHITECTURE.md, STORAGE.md, API_SPECIFICATION.md, RECOVERY.md, TESTING.md, FRONTEND.md, IMPLEMENTATION_PLAN.md 20f/21/22.
- **Q-005 / Backup:** offsite — обязательная часть целевой стратегии (три уровня: локальный / отдельный диск-NAS / удалённый). Шифрование перед передачей и при хранении, проверка целостности, регулярные restore-тесты (monthly local + quarterly offsite). BACKUP_RESTORE.md §1/§2/§4/§5/§6/§8/§9/§10, D-023 уточнён.
- **Q-004 / veraPDF:** включён в целевую конфигурацию optional-компонентов; при недоступности — честный warn `pdfa_unverified` (D-014, QUALITY_ASSURANCE.md §2/§4.2/§7, CONVERSION_ENGINE.md §5.7/§6, ARCHITECTURE.md, IMPLEMENTATION_PLAN.md 13/16/20f).
- **Ресурсный бюджет:** показаны базовый (целевой) и полный режимы без двойного учёта: worker-контейнеры 30.5 GB (veraPDF/restic учтены в overhead), инфраструктура 8 GB, ClamAV 2 GB (базовый), резерв ОС ≥8 GB ⇒ базовый 48.5 GB / полный 53 GB при 64 GB. Лимиты контейнеров обновлены (office 9.5G, pdf 5G, ocr 7.5G, image 4.5G, text 2.5G, maintenance 1.5G). RESOURCE_MANAGEMENT.md §3/§3.1/§6/§13, DEPLOYMENT.md §3, PROJECT.md §7. `optional_pressure` применяется только к ONLYOFFICE/otel.
- **D-011 / Q-007:** исправлена ошибочная привязка text-пула к Q-007; text-пул остаётся в предварительном профиле, параметры подтверждаются нагрузкой этапа 21 (D-040). Профиль 64 GB / 8 ядер — предварительный расчётный, не окончательный; фактический хост — при развёртывании.
- **Q-002 / Q-003:** подтверждены defaults (один admin, multi-user расширяемость, регистрация закрыта; ONLYOFFICE адаптер реализуется на этапе 17, выключен до отдельного подтверждения лицензии).

### Added
- **D-041** — новый ADR: обязательный шифрованный offsite-бэкап через **restic** (новая зависимость обоснована: клиентское шифрование AES-256-CTR+Poly1305, целостность `restic check`, дедупликация, prune, бэкенды sftp/s3/b2/rest). Все 40 исходных ADR сохранены; итого 41 ADR.
- Риски **R-19** (потеря ключей offsite) и **R-20** (недоступность удалённого хранилища); итого 20 рисков.
- CHANGELOG: запись 0.0.1; секреты restic/offsite добавлены в SECURITY.md §14 и DEPLOYMENT.md §5.

### Notes
- Программная реализация не создавалась; изменена только документация этапа 0. 12 принципов, 23 этапа сохранены. Этап 1 не начат.

## [0.0.0] - 2026-12-14

### Added — ЭТАП 0: Архитектура и документация
- PROJECT.md: цели, границы v1, 12 архитектурных принципов, технологический стек с обоснованиями, инварианты, канонические константы, карта документации.
- ARCHITECTURE.md: Modular Monolith + Worker-процессы, 20 модулей (ответственность/интерфейсы/зависимости), процессная модель, диаграммы, потоки данных (upload/convert/events), правила консистентности, путь расширения.
- DATABASE.md: полная схема PostgreSQL (19 таблиц + почасовые агрегаты, enums, индексы, роли/права, append-only аудит), миграционная политика expand/contract, retention, seed/bootstrap.
- API_SPECIFICATION.md: единый контракт REST/WS/SSE/tus, error envelope, пагинация/идемпотентность, матрица доступа, таксономия событий, OpenAPI-политика.
- PLUGIN_SDK.md: манифест, SDK-контракт, файловый протокол runner↔plugin, sandbox-изоляция, lifecycle (install/verify/canary/activate/rollback), security checklist.
- CONVERSION_ENGINE.md: Conversion Router, конвейер исполнения, спецификации инструментов (LibreOffice/ONLYOFFICE/Pandoc/qpdf/Poppler/MuPDF/OCRmyPDF/Tesseract/libvips/ImageMagick), план-матрица форматов (verified только после golden-тестов).
- STORAGE.md: layout /srv/document-platform, контент-адресация/дедупликация/ref_count, tus-flow, Range-стриминг, workdir, корзина/GC/retention, integrity.
- TASK_QUEUE.md: Celery-топология, dispatch через Outbox, state machine (8 статусов), leases/heartbeat, повторы/классы ошибок, отмена, batch parent/child, Event System.
- RESOURCE_MANAGEMENT.md: трёхуровневые лимиты, cgroups v2 + Docker limits + rlimits, Admission Control, Resource Scheduler (PSI, динамическая параллельность), стартовый профиль 64 GB (office 2×4, pdf 2×2, ocr 1×6, image 2×2 + text 2×1), резервы ОС/инфраструктуры, обнаружение перегрузок, план нагрузочной проверки.
- SECURITY.md: модель угроз, периметр (Caddy-only), TLS-режимы, Argon2id, JWT/refresh rotation/reuse detection, API keys, WS tickets, rate limiting, lockout, CORS/CSRF/headers, секреты, аудит, чеклист приёмки.
- FILE_SECURITY.md: сигнатурная валидация, zip/pixel-bombs, активный контент (PDF/Office/SVG/XML), ClamAV (в 0.0.0 — optional; изменено на required fail-closed в 0.0.1), карантин/политики/sanitization, тестовые фикстуры.
- QUALITY_ASSURANCE.md: 4 профиля с параметрами по семействам, конвейер проверок, visual regression (MuPDF+SSIM), шрифты/PDF/A/OCR-confidence, Quality Report schema, verdict→статус, golden-политика.
- RECOVERY.md: таксономия сбоев, lease/dispatch/retry sweeps, startup reconciliation, потеря Redis/PG/disk-full, integrity audit, chaos-сценарии, runbook; RPO ≤5 мин / RTO ≤15 мин (цели).
- BACKUP_RESTORE.md: PITR (WAL + weekly basebackup) + nightly dump + objects rsync/hardlink snapshots, manifest/checksums/верификация, retention 7/4/6, monthly drill, restore runbooks (full/file-level/logical).
- UPDATE_MANAGEMENT.md: пиннинг версий, backup-first обновление с health-gates, maintenance mode, expand/contract, staged-обновления плагинов, rollback-процедуры.
- FRONTEND.md: дизайн-система MD3 на MUI (токены light/dark, типографика, отступы 4dp, shape/elevation/motion), компоненты (Drawer/TopAppBar/Cards/Tables/Dialogs/Snackbar/Forms/states), адаптивность, WCAG 2.1 AA, MUI Icons Rounded; 9 страниц с макетами/данными/действиями; архитектура SPA (TanStack Query/Zustand/realtime-fallback/tus).
- DEPLOYMENT.md: требования к хосту (cgroups v2), подготовка, compose-топология (иллюстративно), Caddy-маршрутизация/TLS, секреты, порядок запуска, логи, smoke/hardening-чеклисты.
- TESTING.md: пирамида (pytest/Vitest/Playwright/locust), compose test-profile, golden-корпус и verified-политика, миграционные/contract/security/chaos-тесты, CI-gates, критерии подтверждения ресурсного профиля.
- IMPLEMENTATION_PLAN.md: 23 этапа (цель/задачи/зависимости/результаты/компоненты/тесты/приёмка/блокировки), граф зависимостей, правила перехода.
- DECISIONS.md: 40 ADR (D-001…D-040), реестр из 10 противоречий с разрешениями, 18 технических рисков (вероятность/последствия/меры), 7 открытых вопросов с defaults.
- AGENTS.md: правила работы для людей и AI-агентов (запреты, процесс этапов, тесты, документация, отчётность).
- CHANGELOG.md: первичная запись.

### Decisions
- Зафиксированы все 12 принципов; противоречия разрешены ADR (MD3-on-MUI, outbox-vs-Redis, cgroup-delegation, text-пул Pandoc, PDF/A-валидация и др.).
- Обоснованные дополнения стека: psycopg3, argon2-cffi, PyJWT, defusedxml; frontend (react-router, RHF+zod, material-color-utilities, fontsource, tus-js-client, openapi-fetch); dev (ruff, mypy, pip-audit, npm audit, locust, msw, axe). Новых обязательных runtime-технологий без обоснования нет.
- Ресурсный профиль 64 GB принят как предварительный (подтверждение — этап 21).

### Notes
- Программная реализация на этапе 0 не создавалась (запрет требования): только документация.
- Переход к этапу 1 — после подтверждения пользователя.
