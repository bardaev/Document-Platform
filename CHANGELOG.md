# CHANGELOG.md

Все значимые изменения проекта документируются в этом файле.
Формат основан на [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/); проект придерживается [Semantic Versioning](https://semver.org/lang/ru/).

Правила ведения (AGENTS.md): запись добавляется на каждом этапе вместе с реализацией/документацией; изменения требований/архитектуры — со ссылкой на ADR в DECISIONS.md; поддержка форматов отмечается только после golden-тестов.

---

## [Unreleased]

### Planned
- Этап 1: репозиторий и инфраструктура (каркас monorepo, образы, compose, CI) — после подтверждения этапа 0.
- Этапы 2–22: см. IMPLEMENTATION_PLAN.md.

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
- FILE_SECURITY.md: сигнатурная валидация, zip/pixel-bombs, активный контент (PDF/Office/SVG/XML), ClamAV optional, карантин/политики/sanitization, тестовые фикстуры.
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
