# QUALITY_ASSURANCE.md — Контроль качества конвертации

Версия: 1.0 (ЭТАП 0). Принцип Quality-first: каждый результат проходит проверки и получает Quality Report. Поддержка форматов не заявляется без golden-тестов.

---

## 1. Профили качества

Профили фиксированы требованием: `fidelity_first`, `editable`, `archival`, `compact`. Профиль выбирается при создании задачи (default — `fidelity_first`), определяет параметры конвертации и набор/строгость проверок.

### 1.1 Параметры по семействам

| Семейство | fidelity_first | editable | archival | compact |
|-----------|----------------|----------|----------|---------|
| office (LibreOffice) | TaggedPDF=true, ExportBookmarks=true, без пережатия изображений (quality 100, no downsample); стили/таблицы сохраняются | предпочитать редактируемые цели (docx/odt/xlsx/ods) вместо pdf; reference-doc для стилей | PDF/A-2b (пост-шаг OCRmyPDF/Ghostscript), embed шрифтов, TaggedPDF | изображения в PDF quality 75, downsample 150 dpi |
| pdf (qpdf/MuPDF) | без lossy-оптимизаций; linearize только по запросу | сохранить текстовый слой, linearize; не растеризовать | PDF/A-2b + валидация (§4.5); метаданные сохраняются | qpdf compress + `mutool clean -gggg -z` |
| image (libvips) | lossless PNG/TIFF или JPEG Q≥95; без resize | — (профиль неприменим, warn skipped) | TIFF/PNG lossless, метаданные сохраняются | WebP Q80; resize long edge ≤ 2560 (настройка) |
| ocr (OCRmyPDF) | optimize 0, deskew/rotate-pages off (сохранить вид), skip-text | skip-text, текстовый слой поверх изображения, deskew on | `--output-type pdfa-2b`, optimize 0, языки зафиксированы | optimize 3 (lossy-сжатие; не для archival) |
| text (Pandoc) | standalone, сохранение структуры/стилей | docx/md с заголовками/списками/таблицами | pdf/a через html→pdf→pdfa-конвейер; либо исходный формат + checksum | компактный html/md без лишних обёрток |

Параметры — данные (`QA.profile_params(family, profile)`), не код в плагинах: плагин получает `ctx.params` и применяет. Изменение параметров профиля — settings + ADR.

### 1.2 Семантика профилей для пользователя (UI-описания)

- **fidelity_first** — максимальное соответствие исходнику (внешний вид, структура).
- **editable** — результат удобен для редактирования (редактируемые форматы, текстовый слой).
- **archival** — долговременное хранение (PDF/A-2b, внедрённые шрифты, lossless).
- **compact** — минимальный размер (допустимы потери качества, отражаются в отчёте).

## 2. Конвейер проверок

Исполняется в Worker после convert/postprocess, до promote. Все проверки потоковые/сэмплированные; QA не должен превышать ~20% времени задачи (таймаут QA — отдельный, при превышении — warn `qa_timeout`, не fail).

| # | Проверка | Инструмент | Содержание |
|---|----------|------------|------------|
| 1 | structural | qpdf --check / zipfile.testzip / заголовки | выход существует, size>0, структура валидна, открывается |
| 2 | mime | таблица сигнатур (File Security) | фактический тип выхода == target_format |
| 3 | pages | pdfinfo / mutool info | страницы > 0; pages_out == pages_in (office/pdf) иначе warn |
| 4 | text_layer | pdftotext | для editable/ocr: извлекаемый текст присутствует |
| 5 | fonts | pdffonts | embedding; список подстановок |
| 6 | pdfa | veraPDF (целевой) / qpdf --json + output intent | для archival/pdfa-целей; без veraPDF — warn pdfa_unverified |
| 7 | visual_regression | MuPDF raster + ImageMagick SSIM | §3 |
| 8 | ocr_confidence | tesseract TSV | средняя уверенность распознавания |
| 9 | editable_structure | zip/XML инспекция | styles.xml, заголовки/таблицы для docx |
| 10 | size_sanity | — | ratio output/input в разумных пределах (аномалии → warn) |

Набор проверок зависит от семейства/профиля/пары (план `qa.checks`); неприменимые — `skipped` с причиной.

## 3. Visual regression

Метод (без новых зависимостей, D-015):

1. Растеризация входа и выхода **MuPDF** (`mutool draw -r 150`) в workdir. Для office-входа эталонный рендер — reference-конвертация LibreOffice с fidelity_first-параметрами (стоимость учитывается; для compact/reference не строится — сравнение только structural+metrics).
2. Сэмплирование страниц: первая, последняя + до 3 равномерных (всего ≤ 5; настройка `qa.visual.max_pages`).
3. Сравнение попарно: `magick compare -metric SSIM ref.png out.png diff.png` → score ∈ [0,1].
4. Пороги (настройки):

| Профиль | pass | warn | fail |
|---------|------|------|------|
| fidelity_first | SSIM ≥ 0.92 | 0.85–0.92 | < 0.85 |
| editable | ≥ 0.90 | 0.80–0.90 | < 0.80 (если рендер применим) |
| archival | ≥ 0.92 | 0.85–0.92 | < 0.85 |
| compact | informational | < 0.70 → warn | не fail (потери ожидаемы) |

5. Diff-изображения сохраняются в `metadata/qa/<job_id>/` (регенерируемо, retention 30 дней) для разбора в UI (Quality Report viewer).
6. Разное число страниц → проверка pages уже дала warn/fail; visual сравнивает min(pages).

Ограничения (честно фиксируются): SSIM на 150 dpi не ловит мелкие шрифтовые различия; для критичных случаев — ручной просмотр diff в UI. Пороги калибруются golden-корпусом (этап 12+).

## 4. Специальные проверки

### 4.1 Шрифты
`pdffonts`: для archival все шрифты emb=yes → иначе fail; подстановки (substituted) → warn со списком. Набор шрифтов в образе: DejaVu, Liberation, Noto (базовые); отсутствующие шрифты — предупреждение, не молчаливая потеря.

### 4.2 PDF/A
- Генерация: OCRmyPDF `--output-type pdfa-2b` (Ghostscript — транзитивная зависимость).
- Валидация: **veraPDF** включён в целевую конфигурацию optional-компонентов (D-014, Q-004 решён). Если валидатор недоступен/не установлен: структурная эвристика (output intent, embedded fonts, отсутствие JS/шифрования по qpdf --json) → максимум `warn` с флагом `pdfa_unverified`; система честно сообщает, что соответствие PDF/A не подтверждено. Заявлять «PDF/A валиден» без veraPDF запрещено.

### 4.3 OCR
tesseract TSV: средняя confidence по словам; ≥ 80 pass, 60–80 warn, < 60 fail (для ocr-пар). Пустой текстовый слой при заявленном OCR → fail. Языки: rus+eng default, расширяемо settings.

### 4.4 Editable
docx/odt: наличие styles.xml/структуры, извлекаемый текст, таблицы не растеризованы. «Редактируемость» — структурная проверка, не обещание визуальной идентичности.

## 5. Quality Report

Хранится в `jobs.quality_report` (jsonb), доступен `GET /jobs/{id}/quality-report`, показывается в Task Manager.

```json
{
  "schema_version": 1,
  "job_id": "uuid",
  "profile": "fidelity_first",
  "verdict": "warn",
  "checks": [
    {"name": "structural", "status": "pass"},
    {"name": "mime", "status": "pass", "details": {"detected": "application/pdf"}},
    {"name": "pages", "status": "pass", "details": {"in": 12, "out": 12}},
    {"name": "fonts", "status": "warn", "details": {"substituted": ["ArialMT"]}},
    {"name": "visual_regression", "status": "pass", "score": 0.96,
     "details": {"pages_compared": 5, "ssim_min": 0.94, "ssim_avg": 0.96, "dpi": 150}}
  ],
  "metrics": {"output_size": 1048576, "input_size": 2097152, "ratio": 0.5,
               "ocr_confidence": null, "fonts_embedded_pct": 92.3},
  "warnings": [{"code": "font_substitution", "message": "ArialMT заменён", "page": null}],
  "tools": {"mutool": "1.24.x", "magick": "7.1.x", "qpdf": "11.x"},
  "duration_ms": 4200,
  "generated_at": "2026-12-14T12:00:00Z"
}
```

## 6. Verdict → статус задачи (D-029)

Статусы задач фиксированы требованием; отдельного «succeeded_with_warnings» нет:

- **pass** → `succeeded`, report приложен.
- **warn** → `succeeded`, `quality_verdict=warn`, warnings в отчёте и уведомлении (severity warning).
- **fail** → `failed`, error.code=`quality_failed`, retryable=false (детерминированный результат; ручной retry возможен, но без изменения параметров даст тот же исход — UI подсказывает сменить профиль).

Проверки со `skipped` не понижают verdict, но отражаются в отчёте (например, pdfa_unverified → warn).

## 7. Пороги и настройки (default)

```
qa.visual.dpi = 150
qa.visual.max_pages = 5
qa.visual.thresholds = {fidelity_first: {pass: 0.92, fail: 0.85}, editable: {pass: 0.90, fail: 0.80},
                        archival: {pass: 0.92, fail: 0.85}, compact: {warn: 0.70}}
qa.ocr.confidence = {pass: 80, fail: 60}
qa.fonts.archival_require_embedded = true
qa.pdfa.verapdf_enabled = true        # целевой валидатор; при недоступности — warn pdfa_unverified
qa.timeout_fraction = 0.2
qa.diff_retention_days = 30
```

Изменение порогов — admin settings + аудит + событие; ужесточение/ослабление фиксируется в CHANGELOG.

## 8. Golden corpus и политика заявленной поддержки

- Корпус: `tests/golden/<family>/<pair>/` — входы (собственные/лицензионно чистые документы), ожидаемые свойства (страницы, текст-якоря, SSIM-базлайн, размеры), допуски.
- Каждая заявленная пара обязана иметь: успешную конвертацию, пройденные проверки, зафиксированные метрики в отчёте теста.
- `verified_pairs` плагина обновляется только по результатам golden-тестов (CI/этап). Registry `/converters` и UI показывают неподтверждённые пары как «не подтверждено», создание задачи по ним → 422.
- Регрессия качества: golden-тесты гоняются на каждом этапе конвертеров и в CI при обновлении инструментов/плагинов; падение SSIM/метрик ниже допуска блокирует релиз.
- Нагрузочная проверка профилей ресурсов — этап 21 (RESOURCE_MANAGEMENT.md §11).

## 9. Производительность QA

- Растеризация только сэмплированных страниц; 150 dpi; лимит параллельного рендера внутри задачи — 1 (не множить процессы).
- QA исполняется в тех же sandbox-лимитах задачи; отдельные rlimits не превышают семейные.
- Для batch: QA каждого ребёнка обязателен; сводный отчёт parent агрегирует verdict детей.
- Метрики QA (duration, verdict distribution, ssim histogram) — OTel + System Overview.

## 10. Тесты QA (этапы 12–16, 21)

- Unit: profile_params, verdict-логика, пороги, маппинг skipped.
- Golden: каждая пара корпуса; намеренно «плохие» выходы (обрезанные страницы, отсутствующие шрифты, пустой OCR) → ожидаемые warn/fail.
- Regression: обновление версии инструмента не должно молча менять метрики за допуски.
- Contract: схема Quality Report валидируется API-тестами.
