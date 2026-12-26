# CONVERSION_ENGINE.md — Движок конвертации

Версия: 1.0 (ЭТАП 0). Принципы: Plugin-first, Quality-first. Format-specific логика живёт в плагинах; ядро (Conversion Router) только маршрутизирует.

**Важно:** матрица форматов ниже — *план*. Пара считается поддерживаемой только после golden-тестов соответствующего этапа (TESTING.md §5). До этого UI/API показывают статус «не подтверждено» и не обещают поддержку (AGENTS.md).

---

## 1. Компоненты

| Компонент | Где исполняется | Ответственность |
|-----------|-----------------|-----------------|
| Conversion Router | API (при создании задачи) | resolve(input, target, profile, options) → ConversionPlan; оценка ресурсов |
| Plugin Registry | API + Worker | активные capabilities, health, версии |
| Plugin SDK runner | Worker | исполнение плана в sandbox subprocess |
| Плагины-конвертеры | Worker sandbox | office-libreoffice, office-onlyoffice (optional), pdf-core, pandoc-text, image-core, ocr-core |
| Quality Assurance | Worker | проверки результата, Quality Report |

## 2. Определение входного формата

- MIME определяется **по сигнатуре байтов** (File Security, таблица сигнатур), не по расширению и не по заголовку клиента. Расширение — подсказка (`declared_ext`), при расхождении приоритет у сигнатуры; конфликт → validation-ошибка или предупреждение в отчёте.
- Нормализация алиасов: `jpg→jpeg`, `tif→tiff`, `htm→html`, `markdown→md`.
- Составные форматы (docx/xlsx/pptx/odt/epub = ZIP+XML): проверка структуры контейнера (qpdf --json для PDF; zip-листинг для OOXML/ODF) без полной распаковки в RAM.

## 3. Conversion Router

Алгоритм `resolve`:

1. Взять `input_mime` (из files), `target_format`, `profile`, `options`.
2. Отобрать активные плагины, чьи capabilities содержат пару `(from, to)` и поддержку профиля.
3. Если пар нет — проверить **многошаговые маршруты** через промежуточные форматы (граф capabilities, поиск пути длиной ≤3; пример: `md → html → pdf`).
4. Если кандидатов несколько — политика выбора: явный `options.engine` > профильные предпочтения (fidelity_first → основной движок семейства) > health > ресурсная стоимость.
5. Собрать `ConversionPlan`: шаги, параметры профиля (QA.profile_params), таймауты, ресурсный класс (`resource_class` = защитные per-job максимумы + оценка потребления для прогноза динамического бюджета, D-042; не фиксированный бюджет).
6. Admission: размер входа ≤ per-family cap; оценка work-места.
7. Нет маршрута → 422 `unsupported_conversion` + `details.available_targets` (из матрицы).

Структура плана (хранится в `jobs.plan`):

```json
{
  "plugin": "office-libreoffice",
  "plugin_version": "1.0.0",
  "family": "office",
  "steps": [
    {"id": "convert", "tool": "soffice", "args_template": "...", "timeout_s": 300,
     "params": {"pdf_export": {"UseTaggedPDF": true, "ExportBookmarks": true}}}
  ],
  "resource_class": {"ram_bytes": 4294967296, "cpu_cores": 2, "disk_multiplier": 2.0},
  "qa": {"profile": "fidelity_first", "checks": ["structural", "mime", "pages", "visual_regression"]}
}
```

## 4. Конвейер исполнения в Worker

Стадии (прогресс маппится на `job.progress`, событие `job.progress` ≤1/с):

1. **prepare** (validating): lease; **processing gate D-049-O3 (`TASK_QUEUE.md` §3.1/§3.2, architecture §23.6; Вариант A — token в `job_attempts`):** lock order `J(jobs FOR UPDATE) → A(job_attempts текущая попытка FOR UPDATE) → F → X → H → O`; текущая A = `SELECT a.* FROM job_attempts a JOIN jobs j ON j.id = a.job_id WHERE j.id = :job_id AND a.attempt_no = j.attempts AND a.finished_at IS NULL FOR UPDATE OF a`, `lease_token` — только `job_attempts.lease_token` (колонки `jobs.lease_token` нет). Gate 1 в tx `validating→processing`: `J FOR UPDATE` → `A FOR UPDATE` текущей попытки → проверить `status='validating'`, `a.lease_token=:token`, `a.worker_id=:worker_id`, `a.finished_at IS NULL`, `jobs.lease_expires_at > clock_timestamp()` → `F` → `files FOR SHARE` → перечитать все `job_inputs`, проверить `processing_allowed = (status='ready' AND infected_at IS NULL AND scan_history_verified=true)` + owner/object_id/object row/sha/размер/формат/admission; stale/expired/нет A/чужой attempt → Case B no-op без перехода/записей; valid lease+blocked → `validating→failed release_blocked` с закрытием A. Gate 2 непосредственно перед открытием: `J FOR UPDATE` первым → `A FOR UPDATE` текущей попытки → проверить `status='processing'`/`a.lease_token`/`a.worker_id`/`a.finished_at IS NULL`/`jobs.lease_owner`/`jobs.lease_expires_at > clock_timestamp()` (повторно перед open) → `F` → `files FOR SHARE` ordered → `H`/`O` → проверить `processing_allowed`/object_id/sha → под locks только `open fd` или hardlink в собственный workdir через guarded Storage Manager API (`open_job_input`; прямой доступ к `objects`/`quarantine` из Worker/плагина запрещён; без copy/read под locks) → commit/release J/A/F/X/H/O; после release Worker читает только открытый fd/immutable workdir (inode удерживается при purge/GC). **Case B stale/expired/attempt_no или token сменился/A закрыта/status другой:** объект не открыт, jobs/job_attempts/events/outbox не меняются, rollback + только свой workdir; **Case A valid lease + blocked:** `processing→failed release_blocked` (`retryable=false`, события в tx, закрыть A) без open/outputs. После успеха workdir + hardlink/копия (copy после release) входа, проверка SHA256.
2. **convert** (processing): sandbox subprocess по шагам плана; промежуточные файлы — в workdir; проверка флага отмены между шагами и в heartbeat.
3. **postprocess**: профильные операции (linearize/optimize/PDF/A), именование результатов.
4. **qa**: QA-конвейер → QualityReport; verdict=fail → задача failed (`quality_failed`).
5. **promote**: **Gate 3:** `J FOR UPDATE` первым → `A FOR UPDATE` текущей попытки → проверить `status='processing'`/`a.lease_token`/`a.worker_id`/`a.finished_at IS NULL`/`jobs.lease_expires_at > clock_timestamp()` → `F` → `X` inputs FOR SHARE → `H/O` outputs → `G`; перечитать `job_inputs` и все входы. **Case B stale/expired/attempt_no или token сменился/A закрыта/status другой:** rollback без outputs/events/изменений job/attempts, только свой workdir; новый Worker продолжает. **Case A valid lease + blocked:** `processing→failed release_blocked` (`retryable=false`) с событиями/outbox в tx и закрытием A; outputs/files/`job_outputs`/ref_count не создаются, workdir очищается. Иначе outputs → объекты + files + job_outputs + финальный статус succeeded + закрытие A (finished/status succeeded) + outbox (одна транзакция).
6. **cleanup**: workdir удаляется всегда (успех/ошибка/отмена).

Sandbox (детали PLUGIN_SDK.md §6, RESOURCE_MANAGEMENT.md §6): отдельный процесс, fs-jail workdir, без сети (исключение: ONLYOFFICE-адаптер через внутреннюю сеть), rlimits (AS, CPU, NPROC, FSIZE), таймауты soft/hard, kill процесс-группы, отдельный uid при возможности.

## 5. Спецификации инструментов

### 5.1 LibreOffice (office, обязательный)

- Вызов: `soffice --headless --norestore --invisible --nodefault --nofirststartwizard -env:UserInstallation=file://<work>/lo_profile --convert-to '<filter:ExportFilterName[:JSON-options]>' --outdir <work>/output <input>`.
- Уникальный профиль на задачу (изоляция, отсутствие гонок); профиль удаляется при cleanup.
- PDF-экспорт: `writer_pdf_Export` / `calc_pdf_Export` / `impress_pdf_Export` с JSON-опциями профиля (TaggedPDF, качество изображений, ExportBookmarks — QUALITY_ASSURANCE.md §3).
- Один процесс на задачу; общий unoserver/UNO-пул в v1 **не используется** (D-013): проще изоляция и восстановление; цена — старт 1–3 с на задачу. Оптимизация пула — будущий ADR после нагрузочных тестов.
- Таймауты 300/600 с; зависание ⇒ SIGTERM группы → SIGKILL; класс ошибки transient.
- Риски: потеря форматирования сложных документов, шрифты (см. §8 и QUALITY_ASSURANCE.md §5), memory spikes (лимит 4 GB/задачу).

### 5.2 ONLYOFFICE (office, необязательный адаптер, D-018)

ONLYOFFICE Docs Community Edition, conversion API (`/converter`): POST с файлом (внутренняя сеть), асинхронный результат. Используется только как альтернативный движок office-пар по явному `options.engine="onlyoffice"` или политике профиля. Адаптер выключен по умолчанию и активируется только после отдельного подтверждения лицензии и условий использования (Q-003/D-018).
- Ограничения CE: лицензия AGPL, лимит одновременных соединений (20) — учитывается в concurrency адаптера (1 задача, отдельный семафор).
- Health-check адаптера; при недоступности Router откатывается к LibreOffice (если пара поддержана) с пометкой в плане.
- Адаптер — единственный sandbox с доступом к внутренней сети (адрес documentserver), наружу — запрещён.

### 5.3 Pandoc (text, обязательный)

- Пары: md/rst/html/docx/epub/txt/latex ↔ (см. матрицу). Вызов: `pandoc --from=<fmt> --to=<fmt> --standalone --output=<out> <input>`; для docx — `--reference-doc` при необходимости.
- PDF напрямую Pandoc не делает (нет LaTeX-движка в стеке): маршрут `text → html → pdf` через LibreOffice (многошаговый план).
- Таймауты 120/240 с; лимит 1 GB; sandbox без сети (никаких `--extract-media` из внешних URL).

### 5.4 qpdf (pdf, обязательный)

- Операции: `--linearize`, `--compress-streams=y --object-streams=generate` (compact), `--split-pages[=n]`, `--pages <range>`, `--rotate`, `--encrypt/--decrypt`, `--check` (структурная валидация), `--json` (инспекция для File Security/QA).
- Таймауты 120/300 с; лимит 2 GB.

### 5.5 Poppler (pdf, обязательный)

- `pdfinfo` (страницы, метаданные, версия PDF), `pdffonts` (шрифты/embedding — QA), `pdftotext` (текстовый слой), `pdftoppm -r <dpi> -png` (растеризация для QA/превью).

### 5.6 MuPDF (pdf, обязательный)

- `mutool draw -r 150 -o <work>/page-%04d.png` (растеризация, альтернатива Poppler), `mutool clean -gggg -z` (compact/garbage collect), `mutool merge` (объединение), `mutool info`.
- Используется для рендера в visual regression (стабильный rasterizer) и превью.

### 5.7 OCRmyPDF + Tesseract (ocr, обязательный)

- `ocrmypdf --language rus+eng --deskew --rotate-pages --skip-text --optimize <0..3> --output-type <pdf|pdfa-2b> --jobs <n> <input> <output>`.
- Ghostscript — транзитивная зависимость OCRmyPDF (PDF/A output); фиксируется в образе.
- Tesseract напрямую: image → txt/tsv (confidence для QA).
- Таймауты 1800/3600 с; защитный per-job max 6 GB; concurrency динамическая (D-042, стартовый ориентир 1). `--jobs` внутри задачи ограничивается 2 (не множить процессы сверх лимита).
- PDF/A: output-type pdfa-2b; валидация veraPDF (включён в целевую конфигурацию, D-014/Q-004) — при недоступности валидатора verdict не может быть pass для archival-проверки PDF/A (максимум warn с пометкой «не валидировано»).

### 5.8 libvips + ImageMagick (image, обязательный)

- libvips (основной, потоковый, экономный по памяти): `vipsthumbnail --size 320x320`, `vips copy in out[Q=85,strip]`, resize/crop/rotate.
- ImageMagick: форматы без поддержки vips, `magick compare -metric SSIM` (QA visual regression), сложные операции.
- SVG: растеризация только после sanitization (FILE_SECURITY.md §5); таймауты 60/120 с; лимит 2 GB; pixel-bomb защита (лимит числа пикселей, §8).

## 6. Матрица форматов (ПЛАН — требует golden-тестов)

Статусы: `plan` (этап реализации), `verified` (после golden-тестов). В v1 на старте все — plan.

| Семейство | Вход → Выход | Инструмент | Этап |
|-----------|--------------|------------|------|
| office | docx, doc, odt, rtf → pdf | LibreOffice | 12 |
| office | xlsx, xls, ods, csv → pdf | LibreOffice | 12 |
| office | pptx, ppt, odp → pdf | LibreOffice | 12 |
| office | docx ↔ odt, doc → docx, rtf → docx | LibreOffice | 12 |
| office | xlsx ↔ ods, csv → xlsx | LibreOffice | 12 |
| office | pptx ↔ odp | LibreOffice | 12 |
| office | docx, xlsx, pptx → pdf (альтернативный движок) | ONLYOFFICE (optional) | 17 |
| pdf | pdf → pdf (linearize/compress/rotate/split/merge/encrypt/decrypt) | qpdf/MuPDF | 13 |
| pdf | pdf → png, jpeg, tiff (постранично, dpi) | MuPDF/Poppler | 13 |
| pdf | pdf → txt | Poppler | 13 |
| pdf | pdf → pdf/a-2b | OCRmyPDF/Ghostscript (+veraPDF валидация) | 13/16 |
| text | md, rst, html, txt, latex, epub, docx ↔ md/html/docx/epub/txt/rst | Pandoc | 14 |
| text | md/html → pdf (через html+LibreOffice) | Pandoc+LibreOffice | 14 |
| image | jpeg, png, webp, tiff, gif, bmp ↔ jpeg, png, webp, tiff (+resize/rotate/optimize) | libvips/ImageMagick | 15 |
| image | svg → png, jpeg, webp, pdf | sanitization + librsvg/ImageMagick | 15 |
| ocr | pdf (скан) → pdf searchable (+pdfa) | OCRmyPDF | 16 |
| ocr | jpeg, png, tiff → pdf searchable, txt | OCRmyPDF/Tesseract | 16 |
| ocr | pdf → txt (OCR при отсутствии слоя) | OCRmyPDF+Poppler | 16 |

Не поддерживается в v1 (явно): pdf → docx (редактируемый) без OCR-эвристик — не обещаем; зашифрованные/повреждённые входы без пароля — validation-ошибка; форматы вне матрицы — 422.

## 7. Профили качества → параметры

Полные таблицы параметров — QUALITY_ASSURANCE.md §3. Кратко:

| Профиль | office | pdf | image | ocr |
|---------|--------|-----|-------|-----|
| fidelity_first | TaggedPDF, без пережатия изображений, bookmarks | без lossy-оптимизаций | PNG/lossless или Q≥95 | optimize 0, deskew off (сохранить вид) |
| editable | docx/odt вместо pdf где возможно; стили сохраняются | linearize | — | skip-text, слой текста поверх |
| archival | PDF/A-2b, embed шрифтов | pdfa-2b + veraPDF | TIFF/PNG lossless | pdfa-2b, optimize 0 |
| compact | сжатие изображений в PDF | qpdf compress + mutool clean -z | WebP Q80 / resize cap | optimize 3 |

## 8. Риски движка и меры

| Риск | Мера |
|------|------|
| Старт LibreOffice 1–3 с/задачу | стартовый ориентир concurrency 2 (динамическая, D-042); будущий пул — отдельный ADR после нагрузки |
| Потеря форматирования | visual regression SSIM + font check; fidelity_first по умолчанию; отчёт предупреждений |
| Отсутствующие шрифты | набор шрифтов в образе (DejaVu, Liberation, Noto); pdffonts-контроль; предупреждение при подстановке |
| Memory spike (большие xlsx/pptx) | rlimit AS 4 GB, kill группы, transient retry с backoff; per-family size cap |
| Pixel-bomb (огромные изображения) | лимит пикселей (напр. 100 MP) до декодирования, проверка заголовков |
| Зависание инструмента | soft/hard timeout, kill процесс-группы, очистка workdir |
| Нестабильность ONLYOFFICE CE | optional, health-check, fallback на LibreOffice |
| Ghostscript CVE (транзитивно) | пиннинг версий, сканирование зависимостей, обновления по UPDATE_MANAGEMENT.md |

## 9. Ошибки инструментов → классы

- exit code таймаута / killed → `transient` (retry).
- «input file corrupted / not supported» → `validation`.
- неизвестная пара/фильтр → `unsupported`.
- ненулевой exit с известным паттерном OOM → `resource`/`transient`.
- неожиданный crash плагина → `permanent` (alert, plugin health_changed).
- QA fail → `quality_failed` (без автоповтора).

Все stderr/stdout инструменты пишутся в лог задачи (ограниченный буфер, без секретов), доступны админу через диагностику; наружу — только классифицированная ошибка.

## 10. Правила расширения

Новый конвертер = новый плагин (PLUGIN_SDK.md): манифест, capabilities, sandbox-исполнение, golden-тесты. Ядро/Router не меняется. Заявленная поддержка пары появляется в `/converters` только после verified-статуса golden-тестов (Registry хранит `verified_pairs` в health/manifest-метаданных).
