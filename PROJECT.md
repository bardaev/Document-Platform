# PROJECT.md — Document Platform

Версия документа: 1.1 (ЭТАП 0; актуализация статуса 2026-12-21)
Дата: 2026-12-14 (обновлено 2026-12-21)
Статус проекта: этап 0 принят; этап 1 «Репозиторий и инфраструктура» реализован и принят (PR #1, CI зелёный); этап 2 «База данных» реализован и подготовлен к независимой проверке (ветка stage/2-database). Бизнес-подсистемы этапов 3+ не реализованы.

---

## 1. Назначение

Document Platform — расширяемая серверная платформа для управления файлами и конвертации документов.

Платформа предоставляет:

- хранение и управление файлами (включая большие файлы, дедупликацию, корзину);
- конвертацию документов через подключаемые конвертеры (Plugin SDK);
- пакетную обработку (batch, parent/child jobs);
- фоновые задачи с приоритетами, повторами, отменой и восстановлением;
- контроль качества результатов конвертации (Quality Report);
- интеллектуальное управление ресурсами сервера (Admission Control, Resource Scheduler, cgroups v2);
- мониторинг, диагностику и восстановление после сбоев;
- резервное копирование и контролируемые обновления;
- единый API для всех клиентов (веб-интерфейс, CLI, скрипты, сторонние приложения).

Первая версия предназначена для **Personal Server под Linux**. Архитектура — Modular Monolith с отдельными процессами Worker — допускает последующее расширение (несколько пользователей, вынос Worker на другие хосты, горизонтальное масштабирование API) без переписывания ядра.

Доступ поддерживается из локальной сети, через VPN и через интернет (HTTPS через Caddy).

## 2. Цели версии 1.0

1. Надёжная загрузка больших файлов (tus protocol, потоковая обработка, SHA256, дедупликация).
2. Конвертация семейств: Office (LibreOffice), PDF (qpdf/Poppler/MuPDF), текст/разметка (Pandoc), изображения (libvips/ImageMagick), OCR (OCRmyPDF/Tesseract). ONLYOFFICE — необязательный адаптер.
3. Полный жизненный цикл задачи: очередь, валидация, обработка, успех/ошибка, отмена, повторы, восстановление после сбоя Worker.
4. Событийная система на PostgreSQL (Outbox) с realtime-доставкой WebSocket/SSE.
5. Веб-интерфейс Material Design 3 (9 страниц, единая дизайн-система).
6. Безопасный публичный доступ: Argon2id, JWT, Refresh Rotation, API Keys, Rate Limiting, изоляция конвертеров, карантин файлов.
7. Управление ресурсами: Adaptive Resource Management (D-042) — авто-обнаружение ресурсов окружения, динамический безопасный бюджет, использование свободных ресурсов, снижение запуска при нагрузке соседей, три режима (adaptive default/performance/conservative), защитные per-job/per-worker/platform лимиты; независимость от конфигурации сервера.
8. Резервное копирование, проверяемое восстановление, контролируемые обновления.
9. Наблюдаемость: OpenTelemetry, health-эндпоинты, страницы System Overview / System Resources.

## 3. Не-цели версии 1.0 (Non-goals)

- Микросервисная декомпозиция и Kubernetes.
- Мультиарендность (multi-tenant) с изоляцией организаций.
- Публичная регистрация пользователей (регистрация закрыта; пользователей создаёт администратор).
- Совместное редактирование документов (ONLYOFFICE используется только как конвертер).
- Мобильные нативные приложения (веб-интерфейс адаптивен).
- Распределённое хранилище (S3-кластеры); локальная файловая система — основной backend, интерфейс хранилища допускает добавление S3 позже.
- Гарантированная поддержка всех мыслимых форматов: поддержка заявляется только после golden-тестов (см. QUALITY_ASSURANCE.md).

## 4. Двенадцать архитектурных принципов

Каждое архитектурное решение обязано соответствовать всем принципам. Противоречия фиксируются в DECISIONS.md.

| # | Принцип | Содержание | Практическое следствие |
|---|---------|------------|------------------------|
| 1 | Material Design | Веб-интерфейс в стиле Material Design 3 | Единая дизайн-система токенов MD3 на базе MUI; см. FRONTEND.md и решение D-008 |
| 2 | API-first | Единый API для всех клиентов | OpenAPI — контракт; веб-интерфейс не имеет приватных эндпоинтов; см. API_SPECIFICATION.md |
| 3 | Plugin-first | Расширяемая система конвертеров через Plugin SDK | Новые конвертеры — плагины с манифестом и capabilities; ядро не содержит format-specific логики; см. PLUGIN_SDK.md |
| 4 | Quality-first | Приоритет качества и проверки результата | Каждый результат проходит QA-конвейер и получает Quality Report; см. QUALITY_ASSURANCE.md |
| 5 | Storage-first | Полноценная работа с большими файлами и хранилищем | Потоковая загрузка/выдача, tus, Range, дедупликация, контент-адресация; файлы никогда не загружаются целиком в RAM; см. STORAGE.md |
| 6 | Reliability-first | Надёжность, идемпотентность, защита от потери данных | PostgreSQL — источник истины; Outbox в одной транзакции с задачей; leases, повторы, восстановление; см. TASK_QUEUE.md, RECOVERY.md |
| 7 | Security-first | Безопасность всех компонентов | Argon2id, JWT rotation, изоляция конвертеров, карантин, rate limiting, audit; см. SECURITY.md, FILE_SECURITY.md |
| 8 | Incremental development | Строго поэтапная реализация | 23 этапа с критериями приёмки и блокировками; см. IMPLEMENTATION_PLAN.md |
| 9 | Resource-aware | Интеллектуальное управление ресурсами | Admission Control, Resource Scheduler, cgroups v2, PSI-метрики, динамическая параллельность; см. RESOURCE_MANAGEMENT.md |
| 10 | Recoverable | Восстановление после сбоев | Leases + heartbeat, reconciliation при старте, WAL-архивирование, проверяемые бэкапы; см. RECOVERY.md, BACKUP_RESTORE.md |
| 11 | Observable | Мониторинг и диагностика | OpenTelemetry traces/metrics/logs, структурные логи, health-эндпоинты, страницы System Overview/Resources; см. DEPLOYMENT.md, ARCHITECTURE.md |
| 12 | Maintainable | Контролируемые обновления и сопровождение | Пиннинг версий, expand/contract миграции, staged-обновления плагинов, rollback; см. UPDATE_MANAGEMENT.md |

## 5. Технологический стек

### Backend

| Технология | Версия (ориентир) | Роль |
|------------|-------------------|------|
| Python | 3.12+ | Язык backend и Worker |
| FastAPI | актуальная стабильная | REST API, WebSocket, SSE, OpenAPI |
| SQLAlchemy | 2.x | ORM/Core, единица работы с PostgreSQL |
| Alembic | 1.x | Миграции схемы БД |
| PostgreSQL | 17 | Источник истины: файлы, задачи, события, аудит, настройки |
| Celery | 5.x | Очередь фоновых задач, Worker-процессы |
| Redis | 7.x | Broker Celery, pub/sub fanout, кэш, rate-limit счётчики. НЕ источник истины |
| psycopg | 3.x (sync+async) | Единый драйвер PostgreSQL для API (async) и Worker (sync), решение D-003 |
| PyJWT | 2.x | JWT access-токены (HS256), решение D-006 |
| argon2-cffi | актуальная | Хеширование паролей Argon2id, решение D-007 |

### Frontend

| Технология | Роль |
|------------|------|
| React 18+ / TypeScript 5 (strict) | UI |
| Vite | Сборка dev/prod |
| Material UI (MUI) v7 | Компонентная база |
| @material/material-color-utilities | Генерация тональных палитр MD3 (обоснованное дополнение, D-009) |
| MUI Icons Rounded | Единая система иконок (`@mui/icons-material`, вариант Rounded) |
| TanStack Query v5 | Серверное состояние, кэш, инвалидация |
| Zustand v5 | Клиентское UI-состояние (тема, drawer, выбор, toasts) |
| react-router v7 | Маршрутизация SPA (обоснованное дополнение, D-009) |
| react-hook-form + zod | Формы и валидация (обоснованное дополнение, D-009) |
| openapi-fetch + openapi-typescript (dev) | Типизированный клиент из OpenAPI (API-first, D-009) |
| @fontsource/roboto | Self-hosted шрифт (без внешних CDN) |

### Инфраструктура

| Технология | Роль |
|------------|------|
| Docker Compose v2 | Оркестрация сервисов на одном хосте |
| Caddy 2 | Единственная публичная точка входа: TLS, reverse proxy, статика frontend, security headers |
| tusd 2 | Resumable uploads (tus 1.0), sidecar с hooks в API |
| Linux cgroups v2 | Лимиты ресурсов контейнеров и (при делегировании) задач |
| OpenTelemetry | Трассировка, метрики, логи; OTLP-экспорт и Prometheus-эндпоинт |
| restic | Обязательный шифрованный offsite-бэкап (уровень 3 стратегии, D-041/Q-005) |

### Конвертеры

| Инструмент | Семейство | Статус |
|------------|-----------|--------|
| LibreOffice (headless `soffice`) | Office | обязательный |
| ONLYOFFICE Docs (conversion API) | Office | необязательный адаптер (D-018) |
| Pandoc | text | обязательный |
| qpdf | PDF | обязательный |
| Poppler (pdftoppm, pdffonts, pdfinfo) | PDF | обязательный |
| MuPDF (mutool) | PDF | обязательный |
| OCRmyPDF (включает Ghostscript как зависимость) | OCR | обязательный |
| Tesseract | OCR | обязательный |
| libvips | Image | обязательный |
| ImageMagick | Image | обязательный |
| ClamAV (clamd) | File Security | целевой, включён (required fail-closed, D-017/Q-006); off — только dev |
| veraPDF | QA (PDF/A валидация) | включён в целевую конфигурацию optional (D-014/Q-004); при недоступности — честный warn «не подтверждено» |

### Тестирование

pytest (unit/integration), Vitest + Testing Library (frontend unit), Playwright (E2E), locust (нагрузочное, dev-зависимость, обоснование D-025).

Все дополнения к стеку перечислены и обоснованы в DECISIONS.md (D-003, D-007, D-009, D-014, D-025, D-041 — restic для обязательного шифрованного offsite-бэкапа). Новых обязательных технологий без обоснования не вводится.

## 6. Ключевые архитектурные инварианты

1. **PostgreSQL — источник истины** для состояния задач, файлов, событий и долговременной истории. Redis — broker, кэш, pub/sub, эфемерные счётчики; потеря Redis не должна приводить к потере данных или невосстановимому состоянию.
2. **Outbox + задача — одна транзакция.** Запись о задаче и событие Outbox создаются в одной транзакции PostgreSQL. Диспетчеризация в Celery выполняется relay-процессом после коммита (D-002, D-027).
3. **Исходные файлы неизменяемы.** Объекты хранятся по SHA256 (content-addressed), результаты конвертации — отдельные объекты. Перезапись входного файла запрещена.
4. **Конвертация никогда не выполняется в HTTP-запросе.** API только ставит задачи; обработка — в Worker-процессах.
5. **Файлы не хранятся в PostgreSQL.** В БД — метаданные и ссылки на объекты файловой системы.
6. **Большие файлы не загружаются целиком в RAM.** Загрузка — tus/потоковая; выдача — чанками с HTTP Range; хеширование — потоковое.
7. **Непроверенный код плагинов не исполняется.** Установка — только администратором, с проверкой контрольной суммы и явной активацией; исполнение — в изолированном sandbox Worker (D-012).
8. **Realtime: WebSocket — основной транспорт, SSE — резервный, REST — источник актуального состояния.** Доставка at-least-once, дедупликация на клиенте по event id (D-026).
9. **Поддержка форматов не заявляется без тестов.** Матрица форматов в CONVERSION_ENGINE.md имеет статус «план» до прохождения golden-тестов этапа.
10. **Пользовательские данные не удаляются без явного основания** (действие пользователя или согласованная retention-политика).

## 7. Канонические константы версии 1.0

Значения по умолчанию; переопределяются конфигурацией (таблица `settings`, источник истины — PostgreSQL). Защитные максимумы и стартовые оценки подлежат уточнению нагрузочными тестами (этап 21); динамический бюджет вычисляется автоматически (D-042) и не является фиксированной конфигурацией.

| Константа | Значение |
|-----------|----------|
| Корень хранилища | `/srv/document-platform/` |
| Подкаталоги | `staging/uploads`, `objects`, `quarantine`, `trash`, `metadata`, `work`, `backups`, `logs` |
| API base path | `/api/v1` |
| tus endpoint | `/files/tus/` (tusd за Caddy) |
| WebSocket | `/api/v1/ws?ticket=<one-time>` |
| SSE | `/api/v1/events/stream` |
| Очереди Celery | `office`, `pdf`, `ocr`, `image`, `text`, `maintenance` |
| Статусы задач | `queued`, `validating`, `processing`, `succeeded`, `failed`, `cancel_requested`, `cancelled`, `retrying` |
| Профили качества | `fidelity_first`, `editable`, `archival`, `compact` |
| Access JWT | HS256, TTL 15 мин, хранится в памяти клиента |
| Refresh token | TTL 30 дней, HttpOnly Secure SameSite=Strict cookie, rotation + reuse detection |
| WebSocket ticket | одноразовый, TTL 30 с |
| API key | префикс `dpk_`, хранится как SHA256-хеш |
| Argon2id | m=65536 KiB, t=3, p=4 |
| Lease задачи | TTL 60 с, heartbeat 15 с, sweep 30 с |
| Попытки | max_attempts=3 (OCR: 2), backoff 30с × 2^n + jitter |
| Celery | acks_late=True, prefetch_multiplier=1, broker visibility_timeout=21600 с |
| Таймауты задач (soft/hard), с | office 300/600, pdf 120/300, ocr 1800/3600, image 60/120, text 120/240 |
| Макс. размер загрузки | 5 GiB (глобально); office 512 MiB, pdf 2 GiB, ocr 1 GiB, image 256 MiB, text 64 MiB |
| Корзина | retention 30 дней; GC объектов с ref_count=0 — grace 7 дней |
| Бэкапы | ежедневно 02:30; retention 7 daily / 4 weekly / 6 monthly; WAL archive_timeout=300 с; уровни: локальный + отдельный диск/NAS + обязательный шифрованный offsite (restic, D-041) |
| Disk admission | свободно ≥ max(20 GiB, 10% тома) |
| TLS (целевой) | public + ACME Caddy; HSTS только public; LAN/VPN — доверенные сертификаты без HSTS; dev без домена не блокируется (D-031) |
| ClamAV | целевой required fail-closed; off только dev (D-017) |
| veraPDF | включён в целевой optional-набор; при недоступности — warn pdfa_unverified (D-014) |
| Управление ресурсами | Adaptive Resource Management (D-042): режим adaptive (default) / performance / conservative; авто-обнаружение окружения; динамический бюджет рассчитывается Resource Budget Manager (RESOURCE_MANAGEMENT.md §3.1/§16), не фиксирован |
| Защитные максимумы задач | per-job protective caps: office 4 GB, pdf 2 GB, ocr 6 GB, image 2 GB, text 1 GB; timeout/NPROC/FSIZE — жёсткие границы безопасности, не отменяются режимами/прогнозом |
| Стартовые оценки параллельности | справочные ориентиры Scheduler: office 2, pdf 2, ocr 1, image 2, text 2 — не константы; фактическая concurrency динамическая |
| Исторический ориентир D-040 | 64 GB / 8 ядер и пример статического бюджета — тестовый ориентир (RESOURCE_MANAGEMENT.md §10), не обязательная конфигурация и не динамический бюджет; актуальная модель — D-042 |

## 8. Роли и доступ

- **admin** — полный доступ: пользователи, плагины, настройки, бэкапы, аудит, ресурсы. Bootstrap: один администратор создаётся при первом развёртывании (CLI/переменные окружения), регистрация закрыта (D-021).
- **user** — свои файлы, задачи, уведомления, профиль, API-ключи. Схема БД поддерживает несколько пользователей с этапа 2; в v1 фактически используется один администратор (Personal Server).
- **API-клиенты** — аутентификация API-ключом со scopes (`files:read`, `files:write`, `jobs:write`, `jobs:read`, `admin:*` только для admin).

## 9. Карта документации

| Документ | Содержание |
|----------|------------|
| PROJECT.md | Цели, принципы, стек, инварианты, константы (этот файл) |
| ARCHITECTURE.md | Модули, процессы, потоки данных, диаграммы |
| docs/architecture/STAGE_5_4_FILE_MANAGER_ARCHITECTURE.md | Stage 5.4 File Manager: полная архитектурная спецификация (D-048) |
| DATABASE.md | Схема PostgreSQL, индексы, миграции, retention |
| API_SPECIFICATION.md | REST/WS/SSE/tus контракт |
| PLUGIN_SDK.md | SDK плагинов, манифест, lifecycle, изоляция |
| CONVERSION_ENGINE.md | Conversion Router, инструменты, матрица форматов |
| STORAGE.md | Файловое хранилище, tus, дедупликация, Range, GC |
| TASK_QUEUE.md | Celery, статусы, повторы, отмена, batch, Outbox |
| RESOURCE_MANAGEMENT.md | Adaptive Resource Management: Discovery/Monitor/Budget/Dynamic Scheduler, режимы, cgroups, защита соседей, защитные лимиты |
| SECURITY.md | Аутентификация, токены, rate limiting, заголовки, сеть |
| FILE_SECURITY.md | Проверка файлов, карантин, вредоносные документы |
| QUALITY_ASSURANCE.md | Профили, проверки, Quality Report, visual regression |
| RECOVERY.md | Сбои, обнаружение, восстановление, reconciliation |
| BACKUP_RESTORE.md | Бэкапы, WAL, retention, restore runbook |
| UPDATE_MANAGEMENT.md | Обновления приложения, миграций, плагинов, rollback |
| FRONTEND.md | Дизайн-система MD3, 9 страниц, архитектура SPA |
| DEPLOYMENT.md | Хост, compose-топология, Caddy, TLS, запуск |
| TESTING.md | Стратегия тестирования, golden corpus, нагрузка, CI |
| IMPLEMENTATION_PLAN.md | 23 этапа: цели, задачи, тесты, приёмка, блокировки |
| DECISIONS.md | ADR-решения, противоречия, решённые вопросы Q-001…Q-007, риски |
| CHANGELOG.md | История изменений |
| AGENTS.md | Правила работы для людей и AI-агентов |

## 10. Критерии готовности версии 1.0

1. Все 23 этапа IMPLEMENTATION_PLAN.md приняты по критериям.
2. Golden-тесты подтверждают заявленную матрицу форматов; непроверенные пары не заявлены.
3. Нагрузочные тесты подтвердили адаптивное управление ресурсами (D-042): динамический бюджет, защита соседей, поведение при pressure CPU/RAM/IO, восстановление после перегрузки; protective caps уточнены измерениями.
4. Тесты восстановления из бэкапа выполнены успешно: local restore drill + обязательный offsite (restic) backup/check/restore drill.
5. Тесты восстановления после сбоя Worker/процессов пройдены (chaos-сценарии), включая ClamAV fail-closed.
6. Security-чеклист SECURITY.md закрыт; публичный доступ только через Caddy; целевой TLS public+ACME, HSTS только public; ClamAV required fail-closed подтверждён.
7. Документация актуальна; CHANGELOG.md ведётся; AGENTS.md соблюдается.

## 11. Правила изменения требований

Согласованные требования (стек, принципы, 23 этапа, статусы, профили качества, модель управления ресурсами) не изменяются исполнителем самостоятельно. Любое необходимое отклонение оформляется как ADR в DECISIONS.md со статусом «предложено» и выносится на подтверждение пользователя. Противоречия между требованиями фиксируются там же с обоснованным вариантом разрешения.
