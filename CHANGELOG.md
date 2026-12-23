# CHANGELOG.md

Все значимые изменения проекта документируются в этом файле.
Формат основан на [Keep a Changelog](https://keepachangelog.com/ru/1.1.0/); проект придерживается [Semantic Versioning](https://semver.org/lang/ru/).

Правила ведения (AGENTS.md): запись добавляется на каждом этапе вместе с реализацией/документацией; изменения требований/архитектуры — со ссылкой на ADR в DECISIONS.md; поддержка форматов отмечается только после golden-тестов.

---

## [Unreleased]

### Planned
- Этапы 4–22: см. IMPLEMENTATION_PLAN.md.

## [0.3.5] - 2026-12-23

### Fixed — ЭТАП 3: аудит — устаревший identity map при повторном SELECT GC (ветка `fix/stage-3-ci`, PR #3)
- **Причина:** в `gc_collect()` кандидат загружался peek-запросом в identity map сессии; повторный `SELECT ... FOR UPDATE SKIP LOCKED` после advisory-блокировки мог вернуть уже загруженный ORM-экземпляр **без обновления атрибутов** — проверки ref_count/created_at выполнялись на устаревших значениях, несмотря на row lock.
- **Исправление (`gc.py`):** повторный SELECT выполняется с `execution_options(populate_existing=True)` — принудительное обновление экземпляра из БД под блокировкой. Порядок блокировок (advisory per-SHA → строка Object → flock), один кандидат за транзакцию, SKIP LOCKED, outbox/аудит/rollback не изменены.
- **Новые детерминированные PG17-тесты (`tests/db/test_storage_lock_protocol.py`):** barrier внутри вызова `try_lock_sha` GC-сессии (после peek, до advisory) с проверкой, что строка уже находится в identity map этой же сессии; другая транзакция коммитит мутацию: (1) `ref_count 0→1` без files-строки (live=0 — только обновлённый ref_count спасает объект) → GC обязан пропустить (skipped_live, refcount_drift), файл и строка целы; (2) `created_at → now()` (омоложение вне grace) → GC обязан пропустить без drift-ошибки. Регрессионная сила доказана: без `populate_existing` оба теста падают, с исправлением — проходят.
- Документация: STORAGE §7 (populate_existing в протоколе), TESTING §2.3 (счётчики).

### Verified (фактически выполнено локально 2026-12-23)
- backend: pytest 141/141 ✓, ruff ✓, format ✓ (119 файлов), mypy strict ✓ (65 файлов).
- DB (реальный PG17): `make test-db` 88/88 ✓ (+2 новых); целевые concurrency/integrity/recovery наборы ×5 — 17/17 каждый ✓; доказательство регрессии: без исправления 2 новых теста падают ✓.
- FS: `make test-fs` 7/7 ✓; `make test-storage-large` 1/1 ✓ (1 GiB, плоский RSS).
- Coverage (combine host+container): storage **90%** (gate ≥85) ✓; backend **90%** (gate ≥80) ✓.
- frontend: eslint ✓, tsc ✓, vitest 9/9 ✓, build ✓; infra: 45/45 ✓; gitleaks: no leaks ✓.

## [0.3.4] - 2026-12-23

### Fixed — ЭТАП 3: второй раунд аудита — протокол блокировок GC/orphan-cleanup (ветка `fix/stage-3-ci`, PR #3)
- **GC — потеря блокировок остальных кандидатов после commit (`gc.py`):** все кандидаты выбирались одним `FOR UPDATE SKIP LOCKED` через `.all()`, а `commit()` внутри цикла освобождал блокировки ВСЕХ строк транзакции — следующие кандидаты обрабатывались без блокировки. Исправлено: **один кандидат за транзакцию** с повторным выбором: peek → `pg_try_advisory_xact_lock(hashtext(sha))` → свежий `FOR UPDATE SKIP LOCKED` по id → перепроверка ref_count/live-ссылок/возраста под обеими блокировками → удаление файла под блокировками до коммита → строка+outbox+аудит+коммит. Пропущенные/занятые SHA исключаются из повторного выбора (без зацикливания); SKIP LOCKED и параллелизм разных SHA сохранены; ошибки FS → rollback без удаления строки.
- **Integrity sweep — гонка «повторная проверка строки → удаление файла» (`integrity.py`):** между SELECT об отсутствии строки и `store.remove()` promote мог закоммитить строку и ready-ссылку. Исправлено: весь интервал проверка→удаление защищён **той же per-SHA advisory-блокировкой**, что и promote/GC, включая случай отсутствующей строки; блокировка удерживается до коммита на каждого сироту.
- **Единый механизм синхронизации (`app/storage/locking.py`, новый):** transaction-scoped advisory-блокировки PostgreSQL `pg_advisory_xact_lock(hashtext(sha256))` — crash-safe (освобождение при commit/rollback/обрыве), работают до появления строки Object. Глобальный порядок блокировок на всех путях: **advisory per-SHA → строка Object (FOR UPDATE/upsert) → flock ObjectStore**; flock не удерживается при захвате advisory (инверсий нет). Promote берёт advisory первой в `_attach_object` (`service.py`) — механизм общий для GC, promote и orphan-cleanup, не только для одного пути. Коллизии hashtext — лишь редкая лишняя сериализация unrelated SHA.
- **Новые детерминированные PG17-тесты (`tests/db/test_storage_lock_protocol.py`):** (1) два старых zero-ref объекта, barrier на удалении первого: после commit первого кандидата GC удерживает СВЕЖУЮ блокировку второго — promote второго SHA блокируется (старый протокол это нарушал), после release GC удаляет, promote re-sealит → ready-файл с физическим объектом, ref_count=1; (2) старый сирот без строки, barrier непосредственно перед физическим удалением (после повторной проверки): promote того же SHA блокируется в окне, после release sweep удаляет, promote re-sealит → ready с объектом; (3) параллельные promote разных SHA + GC — без deadlock, оба ready с файлами, посторонний старый объект собран.
- Документация: STORAGE §7 (фактический протокол, порядок блокировок, per-candidate транзакции, защищённое окно orphan-cleanup), TESTING §2.3 (счётчики).

### Verified (фактически выполнено локально 2026-12-23)
- backend: pytest 141/141 ✓, ruff ✓, format ✓ (119 файлов), mypy strict ✓ (65 файлов).
- DB (реальный PG17): `make test-db` 86/86 ✓ (+3 новых); целевые concurrency/integrity/recovery наборы ×5 — 15/15 каждый ✓.
- FS: `make test-fs` 7/7 ✓; `make test-storage-large` 1/1 ✓ (1 GiB, плоский RSS).
- Coverage (combine host+container): storage **90%** (gate ≥85) ✓; backend **90%** (gate ≥80) ✓.
- frontend: eslint ✓, tsc ✓, vitest 9/9 ✓, build ✓; infra: 45/45 ✓; gitleaks: no leaks ✓.

## [0.3.3] - 2026-12-23

### Fixed — ЭТАП 3: блокирующие замечания независимого аудита Storage Manager (ветка `fix/stage-3-ci`, PR #3)
- **Integrity sweep — защита живых объектов от удаления (`integrity.py`):** `known_shas` строился только из выборки `sample`, и при `fix_safe_orphans=True` объекты вне выборки ошибочно признавались сиротами и удалялись. Теперь определение сирот всегда использует **полный** набор SHA из БД (отдельный лёгкий запрос), `sample` ограничивает только проход проверки целостности; перед удалением сироты отсутствие строки дополнительно перепроверяется (защита от promote, закоммитившего ссылку во время обхода). Защита на уровне функции, не только CLI.
- **GC/promote — гонка удаления (`gc.py`, `service.py`):** GC коммитил удаление строки, а файл удалял после коммита; в этом окне promote того же SHA мог создать ready-файл, ссылающийся на файл, который GC затем удалит. Новый единый протокол (единый порядок блокировок, per-SHA): GC блокирует строку `FOR UPDATE SKIP LOCKED`, перепроверяет пригодность под блокировкой (ref_count/live-ссылки/возраст), удаляет файл **под блокировкой строки до коммита**, затем удаляет строку и коммитит. Promote сериализуется на той же строке через lock-or-insert upsert (`ON CONFLICT DO UPDATE` вместо `DO NOTHING` — берёт блокировку существующей строки) и под блокировкой перепроверяет наличие файла с re-seal из своего источника. Crash между unlink и коммитом → откат, строка с ref_count=0 переживает, новый promote re-sealит; crash после коммита → promote создаёт объект заново. Параллельность разных SHA не ухудшена (SKIP LOCKED, построчные блокировки).
- **SHA256 при seal/дедуп (`objects.py`, `service.py`):** `seal_from` доверял переданным sha256/size и проверял у существующего объекта только размер. Теперь источник потоково перепроверяется (SHA256+размер, чанки 8 MiB) перед размещением, а существующий объект принимается как цель дедупликации только после проверки фактического содержимого; несовпадение → `ObjectCorrupted`, ничего не размещается/не перезаписывается. `complete_promote` проверяет содержимое quarantine (через seal_from) и существующего объекта (`verify`) — повреждённое содержимое не переводит файл в ready. Fail-closed сканирования не ослаблен.
- **Preview — атомарная публикация (`preview.py`):** дефект подтверждён: страницы публиковались по одной, сбой следующей страницы оставлял частичный набор, который затем принимался за `exists`. Теперь весь набор конвертируется во временный каталог и публикуется атомарным rename с маркером завершённости `.complete`; `exists` только при маркере; частичный/legacy-каталог перегенерируется; сбой любой страницы не публикует ничего и не оставляет временных каталогов (исправлена также утечка publish-temp при failed-return). Контракт `PreviewResult` и форматы не изменены.
- **Тестовая инфраструктура:** `tests/db/conftest.py` регистрирует единую метадату (`app.models`) — FK-резолв не зависит от порядка запуска файлов (обнаружено целевыми прогонами).
- **Новые регрессионные тесты:** unit — seal reject (неверный SHA при том же размере; повреждённый существующий объект; потоковая проверка >8 MiB), атомарность preview (сбой страницы не публикует ничего; partial-legacy не `exists`; сбой рендера без staging); DB (реальный PG17) — sample=1/None не удаляет объекты со строками + настоящий сирот удаляется; строка, закоммиченная во время обхода, защищает сироту; детерминированная гонка GC/promote через events (promote блокируется под блокировкой GC, затем re-seal; ready-файл всегда с физическим объектом; ref_count=1); upsert-блокировка строки пропускается GC; crash после unlink до коммита восстанавливается; complete_promote отвергает tampered quarantine и повреждённый существующий объект; promote-дедуп с повреждённым объектом падает с ObjectCorrupted.
- Документация: STORAGE §4/§7/§11 (протокол GC, верификация seal, sample-защита, атомарность превью), TESTING §2.3 (счётчики).

### Verified (фактически выполнено локально 2026-12-23)
- backend: pytest 141/141 ✓ (+6 новых unit), ruff ✓, format ✓ (117 файлов), mypy strict ✓ (64 файла).
- DB (реальный PG17): `make test-db` 83/83 ✓ (+8 новых); целевые GC/promote/integrity/recovery прогоны ×5 — 12/12 каждый ✓ (повторяемость).
- FS: `make test-fs` 7/7 ✓; `make test-storage-large` 1/1 ✓ (1 GiB, плоский RSS).
- Coverage (combine host+container): storage **90%** (gate ≥85) ✓; backend **90%** (gate ≥80) ✓.
- frontend: eslint ✓, tsc ✓, vitest 9/9 ✓, build ✓; infra: 45/45 ✓; gitleaks: no leaks ✓.

## [0.3.2] - 2026-12-23

### Fixed — ЭТАП 3: Database job CI, конфликт host-портов (ветка `fix/stage-3-ci`, PR #3)
- **Причина:** `make test-db` поднимал весь test-profile, включая Caddy с публикацией host-портов 80/443; на GitHub runner порт 443 занят → `failed to bind host port 0.0.0.0:443/tcp: address already in use` (CI run 51403035156).
- **Решение:** DB-интеграционным тестам Caddy не нужен — `make test-db` поднимает только `postgres redis api` (явные сервисы в `up -d --build`); host-порты 80/443 в этом прогоне не публикуются. Compose-файлы, dev/prod-конфигурация и пороги coverage не изменены; PDF-тест и coverage-gate (фиксы [0.3.1]) не затронуты. Полный test-profile с Caddy (SPA 80/443, изоляция портов, publishers только caddy) по-прежнему проверяет локальный infra-smoke `make test-infra` — проверки безопасности не ослаблены.
- Документация: TESTING §2.3 (состав test-db), DEPLOYMENT §11 (test-profile).

## [0.3.1] - 2026-12-23

### Fixed — ЭТАП 3: ошибки GitHub Actions CI (ветка `fix/stage-3-ci`)
- **`test_pdf_oversized_json_branch` (backend job):** тест вызывал настоящий `check_pdf()` и зависел от наличия qpdf на хосте; на GitHub runner qpdf отсутствует → `ToolUnavailable` вместо проверяемой ветки. Тест изолирован от внешней утилиты: `monkeypatch` подменяет `shutil.which` и `subprocess.Popen` фейком, stdout превышает уменьшенный `MAX_JSON_BYTES` — проверяется именно ветка `pdf_too_complex`. Fail-closed поведение production-кода (`qpdf обязателен, иначе ToolUnavailable`) не изменено; тест проходит и при отсутствии qpdf в PATH.
- **`make coverage-gate` (database job):** Makefile предполагал `backend/.venv`, а CI ставит зависимости системным pip → `../backend/.venv/bin/pytest: No such file or directory`. Инструменты gate выбираются по наличию venv: локально `backend/.venv/bin/{pytest,coverage}`, в CI — `pytest`/`coverage` из PATH. Объединение host unit + container DB coverage и пороги сохранены (storage ≥85%, backend ≥80%; фактически 89%/90%).
- **Идемпотентность coverage-gate:** `coverage report` неявно выполняет повторный combine parallel-файлов `.coverage.*` и без `--keep-combined` удалял входные `.coverage.host`/`.coverage.container` → повторный прогон падал («non-existent path»). В report добавлен `--keep-combined`; gate перезапускаем в обоих режимах, входные данные сохраняются.

### Verified (фактически выполнено локально 2026-12-23)
- backend: pytest 135/135 ✓ (включая исправленный тест; он же ✓ с пустым PATH без qpdf), ruff ✓, format ✓, mypy strict ✓ (64 файла).
- frontend: eslint ✓, tsc ✓, vitest 9/9 ✓, production build ✓; infra: 45/45 ✓.
- `make test-db` (реальный PG17): 75/75 ✓; `make test-fs` 7/7 ✓; `make test-storage-large` 1/1 ✓ (1 GiB, плоский RSS).
- `make coverage-gate`: venv-режим ×2 ✓ и CI-режим (системные инструменты в PATH, venv отсутствует) ×2 ✓ — storage 89% (≥85), backend 90% (≥80); gitleaks: no leaks ✓.

## [0.3.0] - 2026-12-23

### Added — ЭТАП 3: Storage Manager (ветка `stage/3-storage`, подготовлен к независимой проверке)
- **Контент-адресуемое хранилище** (`backend/app/storage/`): objects SHA256 (потоковое хеширование, чанки 8 MiB), дедупликация, транзакционный `ref_count` (incref/decref под блокировкой строки), seal 0444/0555; результаты — новые объекты, исходники неизменяемы (STORAGE.md §10). Потоковая запись/чтение, Range-выдача (`open_range`), verify, atomic write + EXDEV-fallback копированием с верификацией.
- **Promote staging→quarantine→objects** с crash-safety: hardlink в quarantine → rename в objects; staging-источник живёт до коммита транзакции; повторный seal под блокировкой строки objects закрывает гонки GC; восстановление `complete_promote`; идемпотентность по `upload_session_id`; сверка declared/actual size (допуск 1%); sanitize имён; источник только из staging/work, без symlink.
- **Структурный scan** (`storage/scan/`): сигнатуры форматов (включая executable/ELF/MZ), PDF (qpdf-проверки, JS/embedded/launch, сложность), ZIP (бомбы, path traversal, ODF/EPUB/OOXML-подтипы), XML/SVG (defusedxml, XXE/billion-laughs, скрипты/внешние ссылки), OLE (макросы), image-проверки; вердикты clean/warn/block + flags в `scan_report`. **ClamAV INSTREAM-клиент** (реальный протокол, потоково, таймаут 120 с) и режимы off/on/required: недоступность/ошибка сканера в on/required → fail-closed (quarantined, никогда не ready); контейнер clamd — этап 20f (D-043, FILE_SECURITY §6).
- **Жизненный цикл и maintenance**: workdir задач (allocate/cleanup); trash/restore/purge с аудитом; retention корзины из settings; GC mark-and-sweep (grace 7 дней, ref_count>0 не трогается); integrity sweep FS↔БД (sample, безопасные сироты); очистка expired staging и orphan workdirs; превью/thumbnails (MuPDF render → libvips, 320px) в `metadata/` с блокировками.
- **Транзакционность (D-002)**: мутации + outbox-события (`file.scan`, `file.ready`, `file.quarantined`, `file.scan_failed`) в одной транзакции PostgreSQL (`events/outbox.py`; relay/потребители — этап 7); append-only аудит (`audit/recorder.py`); runtime-настройки из PG (`core/settings_repo.py`, read-only).
- **CLI**: `storage-gc`, `storage-integrity [--sample N] [--fix-safe-orphans]`, `storage-cleanup`, `storage-preview --sha … --format … [--thumbnail]` (JSON-отчёты; ненулевой exit при ошибках).
- **Конфигурация/образ**: `DP_CLAMAV_HOST`/`DP_CLAMAV_PORT` (host не задан → сканер недоступен, fail-closed); образ API — запинненные qpdf/mupdf-tools/libvips-tools (проектный toolset Worker; сервисные операции в API/CLI до этапа 6, D-043); compose test-profile — rw-монтирование storage для тестов записи + disk-backed `/var/tmp/dp-large-storage` для 1 GiB-теста.
- **Coverage-gates (TESTING §3)**: `.coveragerc` (paths host↔container), `make coverage-gate` (combine host unit + контейнерные DB-тесты; storage ≥85%, backend ≥80%); CI job database выполняет gate; job backend гоняет `tests/fs`; lint покрывает `tests/fs`.
- **Тесты**: +61 unit backend (hashing/sanitize, streaming/objects/seal, scan-сигнатуры/структурные/clamd-фейк, workdir/preview, service); +29 `tests/db` на реальном PG17 (promote/дедуп/lifecycle, GC grace, integrity, trash retention, сироты, preview, large streaming); `tests/fs` (7 host FS: rename/EXDEV/права/recovery/symlinks + 1 GiB streaming/RAM с плоским RSS). Зависимости: defusedxml 0.7.1, olefile 0.47 (+types), pytest-cov 7.1.0 — точные пины + lock.
- **Исправлено при доводке**: гонка тестового фейка `_FakeClamd` (recv(64) мог захватить байты чанка, склеенные с командой на loopback → ложный error/таймаут) — точное чтение полей протокола; форматирование `tests/db/conftest.py`.

### Verified (фактически выполнено локально 2026-12-23)
- backend: ruff ✓, ruff format ✓, mypy strict ✓ (64 файла), pytest 135/135 ✓; frontend: eslint ✓, tsc ✓, vitest 9/9 ✓, build ✓; infra: 45/45 ✓.
- DB (реальный PG17, compose test-profile): `make test-db` 75/75 ✓ (включая storage promote/дедуп/GC/integrity/trash/cleanup/preview/large).
- FS: `make test-fs` 7/7 ✓; `make test-storage-large` 1/1 ✓ (1 GiB hash/seal/read/verify, рост RSS <256 MiB, пик <450 MiB).
- Coverage (combine host+container): storage **89%** (gate ≥85) ✓; backend суммарно **90%** (gate ≥80) ✓.
- gitleaks (пиннингованный образ): no leaks ✓.

### Notes
- Этап 4 не начат. tus/auth API/JWT/Celery/Job Manager/WS/плагины/конвертация/retention-планировщик не реализованы и не имитируются; scan на этапах 3–4 структурный, полный ClamAV required fail-closed с контейнером — этап 20f (зафиксировано в плане).
- Операционные default'ы этапа 3 (операции в API/CLI до этапа 6, toolset образа API, coverage combine) — D-043 (обратимо, перенос в Worker/sandbox — штатная эволюция этапа 6).
- CI на GitHub с хоста не верифицируется (rate-limit/неаутентифицированный gh); все проверки CI выполнены локально. PR создаётся пользователем вручную.

## [0.2.1] - 2026-12-21

### Fixed — ЭТАП 2: замечания независимой проверки (PR #2, ветка stage/2-database)
- **Events append-only (DATABASE §3.11):** миграция 0001 — app_rw на events: SELECT/INSERT + column-level `UPDATE (published_at)`; табличные UPDATE/DELETE отозваны (табличный UPDATE переопределял бы колонковый). DELETE зарезервирован за retention-механизмом своего этапа. Интеграционные тесты (6): INSERT/SELECT/UPDATE published_at разрешены; UPDATE type/payload и DELETE запрещены; остальные права app_rw и права app_migrator/app_ro/backup не нарушены; каталожные проверки has_table_privilege/has_column_privilege.
- **Уникальность корневых папок (DATABASE §3.4):** `uq_folders_owner_parent_name` — `NULLS NOT DISTINCT` (PG17) в модели, миграции и реальной схеме; дубликаты корневых папок одного владельца отклоняются. Тесты (4 + каталог): дубликат в корне отклонён; разные имена в корне разрешены; одинаковые имена под разными родителями и у разных владельцев разрешены; downgrade проверен cycle-тестом.
- **Bootstrap-admin конфликт username:** существующий admin → идемпотентный успех без изменений; существующий пользователь с ролью user → ненулевой код и сообщение о конфликте; существующая запись (роль/хеш) не изменяется. Тесты: повтор admin без изменения hash; конфликт с user-ролью → ошибка, запись без изменений; создание нового admin с Argon2id-верификацией сохранено.
- Документация: DATABASE §3.4/§3.11 (фактические механизмы), TESTING §6, IMPLEMENTATION_PLAN (статус этапа 2), комментарий db-roles.sh о per-migration исключениях append-only.

## [0.2.0] - 2026-12-21

### Added — ЭТАП 2: База данных (ветка stage/2-database, подготовлен к независимой проверке)
- **Полная ORM-схема по DATABASE.md** (SQLAlchemy 2, `Mapped`/`mapped_column`, mypy strict): 22 таблицы, 11 PostgreSQL ENUM; модели по логическим модулям (`auth`, `storage`, `files`, `jobs`, `events`, `audit`, `plugins`, `resources`, `backup`, settings в `core`), единый metadata (`app/models.py`). UUID PK с `gen_random_uuid()`, BIGSERIAL (events/audit_log/resource_samples/job_attempts), JSONB/INET/pg_lsn (кастомный тип `PG_LSN`)/timestamptz/text[]; все FK с RESTRICT/CASCADE по спецификации; циклический FK files→jobs и deferrable `plugins.active_version_id` (INITIALLY DEFERRED) создаются через ALTER; CHECK/UNIQUE/partial unique indexes (включая `ux_files_ready_name` с `NULLS NOT DISTINCT` — усиление для корневой папки, зафиксировано в DATABASE §3.6); server defaults. D-042-таблицы (`resource_budget_history`, `resource_usage_stats`) и почасовые агрегаты (`resource_samples_hourly`) включены.
- **Alembic**: `backend/alembic.ini` + `migrations/env.py` (URL из Settings/секрет-файла, не в ini — исключает interpolation-ошибки и утечку пароля в traceback); единственная линейная миграция `0001_initial_schema` (один head); гранты ролям внутри миграции; downgrade снимает FK/таблицы/ENUM; повторный upgrade — no-op; `create_all` при старте API не используется.
- **Роли PostgreSQL** (`deploy/scripts/db-roles.sh`, bootstrap от администратора БД отдельно от миграций): `app_rw` (доменные SELECT/INSERT/UPDATE/DELETE + последовательности; **без UPDATE/DELETE на audit_log**; без DDL), `app_migrator` (DDL, только Alembic), `app_ro` (SELECT), `backup` (SELECT + SELECT последовательностей, без nextval/записи/DDL); все `NOSUPERUSER NOCREATEDB NOCREATEROLE`; пароли из файлов `/run/secrets/*_password` (не в argv/SQL); `ALTER DEFAULT PRIVILEGES` для будущих таблиц; гранты применяются к целевой БД (POSTGRES_DB контейнера).
- **Подключение/конфигурация**: Settings расширен `DP_DB_*` (runtime app_rw / migrator app_migrator, размеры пулов); секреты только из файлов (`core/secrets.py`), значения не в repr/логах; async engine/session для API и sync для Worker/миграций (один драйвер psycopg3, D-003); lifecycle пулов в lifespan (dispose при остановке); недоступность БД → честный error в readyz.
- **readyz**: реальные проверки PostgreSQL (SELECT 1) и каталогов хранения (`core/storage_check.py`: наличие/доступность, запись только logs); redis/clamd — явно pending. Container-healthcheck api = liveness (миграции — явный шаг оператора, не автоматический).
- **CLI** (`python -m app.cli`): `migrate`/`current`/`heads` (Alembic как app_migrator), `seed-settings` (идемпотентно, `ON CONFLICT DO NOTHING`, подсчёт inserted по before/after — rowcount psycopg для ON CONFLICT недостоверен), `bootstrap-admin` (Argon2id D-007 m=65536/t=3/p=4; пароль из secret-файла/env/интерактивно; `make bootstrap-admin` монтирует `deploy/secrets/bootstrap_admin_password` как secret; идемпотентно; верификация роли и хеша после создания; валидация username), `check-storage` (host-side, полный список каталогов).
- **Seed defaults** (`core/settings_defaults.py`): значения из действующих документов — resources.mode=adaptive, protective per-job caps (RESOURCE §3), ceilings=null/auto, reserves/thresholds (RESOURCE §13), retention (DATABASE §7), security.clamav.mode=required, security.verapdf.enabled=true, qa.* (QUALITY §7), quota.user_bytes=null (STORAGE), backup.offsite.required=true (D-041). Retention-задачи не реализованы (границы этапа).
- **Compose/секреты**: api — DP_DB_* + секреты app_rw/app_migrator; postgres — секреты 4 ролей; test-profile — отдельная БД `document_platform_test`, mount `tests/db`, все 4 роли для role-тестов; PostgreSQL без опубликованного порта, internal-сеть сохранена; `secrets-init`/`check-env` расширены; `.env.example` — DB-параметры и DP_API_UID/GID для tmp-корня.
- **Makefile/CI**: `db-roles`, `migrate`, `db-current`, `db-heads`, `seed-settings`, `bootstrap-admin`, `check-storage`, `test-db` (self-contained на реальном PG17); CI job `database`; lint покрывает migrations и tests/db.
- **Тесты**: unit backend 73 (metadata/типы/defaults, DB-config/секреты, Argon2id, seed-значения, storage-check, CLI; health-тесты этапа 1 обновлены под реальные проверки); `tests/db` 32 на реальном PostgreSQL 17 (migration/constraint/role/seed/bootstrap/downgrade-upgrade cycle). Зависимости: sqlalchemy[asyncio] 2.1.10, alembic 1.20.1, psycopg[binary,pool] 3.3.10, argon2-cffi 25.1.0 — точные пины + requirements.lock.

### Verified (фактически выполнено локально)
- backend: ruff ✓, ruff format ✓, mypy strict ✓ (38 файлов), pytest 73/73 ✓; frontend: eslint/tsc/vitest/build ✓ (без изменений); infra: 45/45 ✓ (smoke обновлён: db-roles+migrate перед проверками).
- DB (реальный PG17, compose test-profile): upgrade на чистой БД ✓; 22 таблицы + 11 ENUM + индексы/constraints в pg_catalog ✓; один head ✓; downgrade base ✓; повторный upgrade ✓; сохранность данных при повторном upgrade ✓; constraint-тесты реальным SQL ✓; права всех 4 ролей подключением ✓ (audit append-only, без DDL у runtime, без superuser, default privileges); seed идемпотентен ✓; bootstrap-admin идемпотентен + верификация ✓.

### Notes
- Этап 3 не начат. Storage Manager/tus/auth API/JWT/Celery/Job Manager/Outbox/WS/плагины/конвертация/frontend-страницы/retention jobs/backup manager/Resource Manager не реализованы и не имитируются. Стек, 12 принципов, Modular Monolith, ADR, нумерация этапов сохранены.
- Уточнения документов (согласованы заданием этапа 2): DATABASE §3.1 — bootstrap-admin CLI создаётся на этапе 2, интеграция с auth — этап 5; DATABASE §3.6 — `NULLS NOT DISTINCT` для уникальности имён готовых файлов в корне; PROJECT/IMPLEMENTATION_PLAN — актуальный статус этапов 1–2 (CI этапа 1 на GitHub: success).
- Ограничения (честно): «копия production-данных» — детерминированный seed-датасет + полный downgrade/upgrade-цикл (production-БД ещё нет, N-1→N проверка появится с первой реальной миграцией); PG17 RESTRICT поднимает SQLSTATE 23503 (ForeignKeyViolation) — проверено эмпирически; nextval требует USAGE — backup/app_ro получили только SELECT на последовательности.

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
