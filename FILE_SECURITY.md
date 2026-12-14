# FILE_SECURITY.md — Безопасность файлов

Версия: 1.0 (ЭТАП 0). Принципы: Security-first, Quality-first, Storage-first. Проверка файлов — обязательный этап между загрузкой и доступностью; конвертация непроверенного файла запрещена.

---

## 1. Место в конвейере

```
tus finish → SHA256 (stream) → quarantine → scan job (maintenance)
  → структурные проверки + сигнатура + активный контент + ClamAV (optional)
  → clean: promote → objects, file.ready
  → infected/suspicious: карантин по политике, уведомление, без promote
```

Файл в статусе `quarantined` недоступен для скачивания/конвертации (кроме admin-разбора). Сканирование — фоновая задача (не в HTTP-запросе), потоковое, с таймаутом 600 с и лимитами памяти.

## 2. Валидация при загрузке (pre-create / post-finish)

1. **Размер**: declared ≤ глобальный cap (5 GiB) и per-family cap; фактический после finish сверяется с declared (расхождение > 1% → validation-ошибка, сессия отменяется).
2. **Имя файла**: sanitize — запрет `/`, `\`, `\0`, управляющих символов; Unicode NFC; длина ≤ 255; обрезка пробелов/точек по краям; имя никогда не используется как путь FS (объекты — по SHA256, traversal невозможен по построению).
3. **Сигнатура vs расширение**: MIME определяется по байтам (§3); расхождение с `declared_ext` — предупреждение в scan_report; исполняемые типы (PE/ELF/scripts) вне заявленной матрицы → block.
4. **Квоты/admission**: RESOURCE_MANAGEMENT.md §7.

## 3. Таблица сигнатур (основные)

| Формат | Сигнатура | Уточнение |
|--------|-----------|-----------|
| PDF | `25 50 44 46 2D` (%PDF-) | версия из заголовка; структура — qpdf --json |
| PNG | `89 50 4E 47 0D 0A 1A 0A` | |
| JPEG | `FF D8 FF` | |
| GIF | `GIF87a` / `GIF89a` | |
| TIFF | `49 49 2A 00` / `4D 4D 00 2A` | |
| WebP | `RIFF....WEBP` | |
| BMP | `42 4D` | |
| ZIP-контейнеры | `50 4B 03 04` | docx/xlsx/pptx: `[Content_Types].xml`; odt/ods/odp: `mimetype`; epub: `mimetype`+`META-INF/container.xml` |
| OLE (doc/xls/ppt) | `D0 CF 11 E0 A1 B1 1A E1` | |
| RTF | `7B 5C 72 74 66` ({\rtf) | |
| SVG | XML-текст с `<svg` | только после sanitization (§6) |
| TXT/MD/CSV/RST | эвристика текста (UTF-8/валидность, доля управляющих символов) | |
| HTML | XML/текст с тегами | preview sanitization; конвертация Pandoc без исполнения |

Неизвестная сигнатура → `unsupported_media_type` (415) / scan suspicious по политике. Определение MIME — собственная таблица сигнатур (D-016, без python-magic); `file` CLI — перекрёстная проверка в диагностике.

## 4. Проверки контейнеров и бомб

- **ZIP (OOXML/ODF/epub)**: чтение central directory без распаковки (`zipfile.infolist`):
  - суммарный uncompressed size > min(2 GiB, 20 × размер входа) → `zip_bomb` block;
  - коэффициент сжатия > 100:1 → suspicious;
  - вложенные архивы глубиной > 3 → suspicious;
  - число записей > 10 000 → suspicious;
  - пути записей с `..`/абсолютные → block (zip-slip).
- **PDF**: `qpdf --json` (без рендера): наличие `/JavaScript`, `/JS`, `/OpenAction`, `/AA`, `/Launch`, `/EmbeddedFiles`, `/URI`, шифрование, битый xref, число страниц > лимита (напр. 20 000) → suspicious.
- **Pixel-bomb (изображения)**: размеры из заголовков до декодирования; width × height > 100 MP → block; анимационные GIF с кадров > 1000 → suspicious.
- **OLE**: размер потока макросов, наличие `VBA`/`_VBA_PROJECT` → macro-флаг (§5).
- Все проверки потоковые/по метаданным; полная распаковка в RAM запрещена.

## 5. Активный контент и вредоносные документы

| Угроза | Детекция | Политика default |
|--------|----------|------------------|
| PDF JavaScript / OpenAction / Launch | qpdf --json | suspicious → block до разбора; optional sanitization (§7) |
| PDF EmbeddedFiles | qpdf --json | warn (файл доступен, флаг в отчёте) |
| Office макросы (docm/xlsm/pptm, vbaProject.bin, OLE VBA) | zip-листинг / OLE-директория | warn + макросы не исполняются никогда (LibreOffice macro security=high в профиле); строгий режим — block |
| SVG script/on*/external entities/foreignObject | парсинг (defusedxml, D-016) | sanitization обязательна до растеризации; неочищаемый → block |
| HTML script/iframe | парсинг | preview sanitization; конвертация без исполнения |
| XXE / billion laughs (XML-форматы) | defusedxml (запрет DTD/entities) | block |
| Вирусы/трояны | ClamAV (optional, §6) | infected → block + карантин |
| Исполняемые файлы вне матрицы | сигнатура PE/ELF/MZ | block |

Конвертеры запускаются в sandbox без сети и с отключённым исполнением макросов/скриптов; даже пропущенный активный контент не должен получить исполнение (эшелонированная защита).

## 6. ClamAV (необязательный компонент, D-017)

- Контейнер `clamav` (профиль compose `optional`), clamd TCP 3310 только внутренняя сеть; freshclam обновление баз по расписанию.
- Сканирование: `INSTREAM` потоково чанками (без загрузки файла в RAM), таймаут 120 с, размер ≤ cap.
- Режимы (`security.clamav.mode`): `off` (default для Personal Server) → `scan_status=skipped`, структурные проверки всё равно выполняются; `on` → обязательное сканирование; `required` → при недоступности clamd новые файлы не принимаются (admission 503).
- `clamav.on_error`: `allow_with_warning` (default) | `block`. Ошибка сканирования → `scan_status=error`, политика по настройке, alert.
- Результат: имя угрозы в scan_report (без содержимого файла), событие `file.scan_failed`/notification `quarantine_detected`, аудит `scan.blocked`.

## 7. Карантин и политики

Статусы: `files.status=quarantined` + `scan_status ∈ pending|scanning|clean|infected|suspicious|skipped|error`.

- **clean/skipped** → promote в objects, `status=ready`, событие `file.ready`.
- **infected** → остаётся в `quarantine/<sha>`, скачивание/конвертация запрещены (403 `scan_blocked`), уведомление admin/user, retention 30 дней → purge (аудит).
- **suspicious** → default block до разбора; admin: `POST /files/{id}/rescan` или явное release (аудит `file.release`, событие) либо purge. Настройка `security.suspicious_policy=block|warn_allow`.
- **error** → retry scan (transient), после 3 попыток — block + alert.
- Sanitization (optional, `security.sanitize_pdf=true`): `mutool clean -sanitize` (удаление JS/embedded/launch) создаёт **новый объект**; исходник остаётся в карантине; результат помечается `sanitized=true` в scan_report. Для SVG — очистка скриптов/событий/внешних ссылок перед растеризацией.
- Повторное сканирование при обновлении баз ClamAV — по запросу admin (batch rescan), не автоматически в v1.

## 8. Производительность и лимиты сканирования

- scan job: family=maintenance, timeout 600 с, RAM ≤ 512 MB (потолочные проверки по метаданным).
- Чтение входа — чанками 8 MiB; ClamAV INSTREAM — тем же потоком.
- Очереди сканирования не должны блокировать конвертацию: отдельный лимит concurrency сканов (2) внутри maintenance.
- Большие PDF: qpdf --json потоковый; лимит страниц/объектов для инспекции; при превышении — suspicious (ручной разбор).

## 9. События, аудит, уведомления

- События: `file.quarantined`, `file.ready`, `file.scan_failed` (payload: scan_status, reason, threats).
- Аудит: `scan.blocked`, `file.release`, `file.purge`, `scan.policy_change`.
- Уведомления: `quarantine_detected` (severity error/warning), ссылка на файл и отчёт.
- scan_report (jsonb в files): версии сигнатур/баз ClamAV, найденные флаги, verdict, sanitized, длительность.

## 10. Тесты (этапы 3/20/21)

Фикстуры (безопасные тестовые образцы): EICAR, zip-bomb (малый архив с большим uncompressed), PDF с /JavaScript и /OpenAction, docm с пустым макросом, SVG со script/XXE, изображение с заявленными 100 MP+, файл с расхождением расширение/сигнатура, zip-slip пути, битый PDF.

Проверки: классификация (clean/infected/suspicious/block), недоступность quarantined для download/convert, идемпотентность повторного finish/scan, потоковость (пик RAM скана ≤ лимита), таймауты, политики off/on/required, sanitization создаёт новый объект и не трогает исходник.

## 11. Инварианты (чеклист)

1. Ни один файл не становится `ready` без scan job (кроме явно настроенного skipped-режима — структурные проверки всё равно обязательны).
2. Исходник неизменяем; sanitization — новый объект.
3. Имя пользователя никогда не формирует путь FS.
4. Полная распаковка/декодирование больших файлов в RAM запрещены.
5. Карантин не отдаётся наружу; release — явное admin-действие с аудитом.
6. Обновление политик — settings + аудит + событие; молчаливое ослабление запрещено.
