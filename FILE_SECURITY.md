# FILE_SECURITY.md — Безопасность файлов

Версия: 1.1 (ЭТАП 0, уточнения 2026-12-14). Принципы: Security-first, Quality-first, Storage-first. Проверка файлов — обязательный этап между загрузкой и доступностью; конвертация непроверенного файла запрещена. ClamAV включён в целевую конфигурацию, поведение **fail-closed** (Q-006/D-017).

---

## 1. Место в конвейере

```
tus finish → SHA256 (stream) → quarantine → scan job (maintenance)
  → структурные проверки + сигнатура + активный контент + ClamAV (целевой required)
  → clean: promote → objects, file.ready
  → infected/suspicious: карантин, уведомление, событие, без promote
  → error/недоступность сканера: FAIL-CLOSED — остаётся quarantined, конвертация запрещена, retry
```

Файл в статусе `quarantined` недоступен для скачивания/конвертации (кроме admin-разбора) и **остаётся в карантине до завершения обязательных проверок**. Сканирование — фоновая задача (не в HTTP-запросе), потоковое, с таймаутом 600 с и лимитами памяти. Структурные проверки выполняются независимо от наличия антивируса.

## 2. Валидация при загрузке (pre-create / post-finish)

1. **Размер**: declared ≤ глобальный cap (5 GiB) и per-family cap; фактический после finish сверяется с declared (расхождение > 1% → validation-ошибка, сессия отменяется).
2. **Имя файла**: sanitize — запрет `/`, `\`, `\0`, управляющих символов; Unicode NFC; длина ≤ 255; обрезка пробелов/точек по краям; имя никогда не используется как путь FS (объекты — по SHA256, traversal невозможен по построению).
3. **Сигнатура vs расширение**: MIME определяется по байтам (§3); расхождение с `declared_ext` — предупреждение в scan_report; исполняемые типы (PE/ELF/scripts) вне заявленной матрицы → block.
4. **Квоты/admission**: RESOURCE_MANAGEMENT.md §7 (включая отказ при недоступности clamd в required-режиме).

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
| SVG | XML-текст с `<svg` | только после sanitization (§5) |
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
| Вирусы/трояны | **ClamAV (целевой required, §6)** | infected → block + карантин + событие |
| Исполняемые файлы вне матрицы | сигнатура PE/ELF/MZ | block |

Конвертеры запускаются в sandbox без сети и с отключённым исполнением макросов/скриптов; даже пропущенный активный контент не должен получить исполнение (эшелонированная защита).

## 6. ClamAV (целевой компонент, required fail-closed, D-017)

- Контейнер `clamav` включён в целевую конфигурацию (compose default), clamd TCP 3310 только внутренняя сеть; freshclam обновление баз по расписанию; health-check clamd.
- **Этап 3 (реализовано):** INSTREAM-клиент (`app/storage/scan/clamav.py`, потоково чанками, таймаут 120 с) и семантика режимов; подключение `DP_CLAMAV_HOST`/`DP_CLAMAV_PORT` (default 3310). Host не задан → сканер недоступен; в `on`/`required` это fail-closed (файл остаётся quarantined, никогда не ready). Контейнер `clamav`/freshclam приходят с security-контуром этапа 20f; структурные проверки (§4) выполняются всегда, независимо от режима ClamAV.
- Сканирование: `INSTREAM` потоково чанками (без загрузки файла в RAM), таймаут 120 с, размер ≤ cap.
- **Режимы (`security.clamav.mode`)**:
  - `required` (**целевой/production default**): ClamAV обязателен. Файл остаётся в quarantine до завершения обязательных проверок; успешное сканирование разрешает дальнейшую обработку; обнаружение угрозы → quarantine + событие. Недоступность clamd → admission отклоняет новые загрузки (503), уже загруженные файлы остаются quarantined; конвертация/скачивание запрещены до успешного сканирования.
  - `on`: сканирование обязательно для обработки; приём загрузок не блокируется при недоступности сканера, но файлы остаются в карантине до успешного сканирования (fail-closed processing).
  - `off`: **только dev/test**; `scan_status=skipped`; структурные проверки обязательны всегда; в production-профиле запрещён (валидация settings отклоняет off).
- **Fail-closed (обязательно):** ошибка сканирования, недоступность сканера или невозможность получить достоверный результат НЕ разрешают конвертацию. Файл остаётся quarantined (`scan_status=error/pending`), выполняется retry с backoff + alert; после восстановления сканера проверка повторяется (авто-retry по восстановлению health + admin `POST /files/{id}/rescan`). Настройка `on_error=allow_with_warning` **удалена** как противоречащая требованию.
- Результат: имя угрозы в scan_report (без содержимого файла), событие `file.scan_failed`/notification `quarantine_detected`, аудит `scan.blocked`.

## 7. Карантин и политики

Статусы: `files.status=quarantined` + `scan_status ∈ pending|scanning|clean|infected|suspicious|skipped|error`.

- **clean** (и `skipped` только в dev/off-режиме) → promote в objects, `status=ready`, событие `file.ready`. В required-режиме `skipped` невозможен: отсутствие достоверного результата = fail-closed.
- **infected** → остаётся в `quarantine/<sha>`, скачивание/конвертация запрещены (403 `scan_blocked`), уведомление admin/user, событие, retention 30 дней → purge (аудит).
- **suspicious** → default block до разбора; admin: `POST /files/{id}/rescan` или явное release (аудит `file.release`, событие) либо purge. Настройка `security.suspicious_policy=block|warn_allow`.
- **error / недоступность сканера** → fail-closed: файл quarantined, конвертация запрещена; retry scan (transient) с backoff; после 3 попыток — block + alert critical; при восстановлении clamd — автоматический повтор проверки ожидающих файлов + admin rescan.
- Sanitization (optional, `security.sanitize_pdf=true`): `mutool clean -sanitize` (удаление JS/embedded/launch) создаёт **новый объект**; исходник остаётся в карантине; результат помечается `sanitized=true` в scan_report и проходит полный scan. Для SVG — очистка скриптов/событий/внешних ссылок перед растеризацией.
- Повторное сканирование при обновлении баз ClamAV — авто-retry ожидающих + admin batch rescan.

## 8. Производительность и лимиты сканирования

- scan job: family=maintenance, timeout 600 с, RAM ≤ 512 MB (потолочные проверки по метаданным).
- Чтение входа — чанками 8 MiB; ClamAV INSTREAM — тем же потоком.
- Очереди сканирования не должны блокировать конвертацию: отдельный лимит concurrency сканов (2) внутри maintenance.
- Большие PDF: qpdf --json потоковый; лимит страниц/объектов для инспекции; при превышении — suspicious (ручной разбор).

## 9. События, аудит, уведомления

- События: `file.quarantined`, `file.ready`, `file.scan_failed` (payload: scan_status, reason, threats).
- Аудит: `scan.blocked`, `file.release`, `file.purge`, `scan.policy_change`.
- Уведомления: `quarantine_detected` (severity error/warning), `resource_alert` при недоступности clamd (critical), ссылка на файл и отчёт.
- scan_report (jsonb в files): версии сигнатур/баз ClamAV, найденные флаги, verdict, sanitized, длительность.

## 10. Тесты (этапы 3/20/21)

Фикстуры (безопасные тестовые образцы): EICAR, zip-bomb (малый архив с большим uncompressed), PDF с /JavaScript и /OpenAction, docm с пустым макросом, SVG со script/XXE, изображение с заявленными 100 MP+, файл с расхождением расширение/сигнатура, zip-slip пути, битый PDF.

Проверки: классификация (clean/infected/suspicious/block), недоступность quarantined для download/convert, идемпотентность повторного finish/scan, потоковость (пик RAM скана ≤ лимита), таймауты, sanitization создаёт новый объект и не трогает исходник.

**Fail-closed сценарии (обязательны):**
- clamd остановлен (required) → новая загрузка 503; уже загруженный файл quarantined; конвертация/скачивание запрещены.
- Ошибка сканирования / таймаут clamd / недостоверный результат → файл quarantined, конвертация запрещена, retry + alert.
- Восстановление clamd → авто-retry/rescan → clean → ready → конвертация разрешена.
- Режим off отклоняется валидацией settings в production-профиле; структурные проверки выполняются в любом режиме.
- infected → карантин + событие + уведомление; повторное сканирование после обновления баз.

## 11. Инварианты (чеклист)

1. Ни один файл не становится `ready` без завершения обязательных проверок; в required-режиме отсутствие достоверного результата ClamAV = fail-closed (карантин), а не skipped.
2. Ошибка/недоступность сканера никогда не разрешает конвертацию (fail-closed).
3. Исходник неизменяем; sanitization — новый объект, проходящий полный scan.
4. Имя пользователя никогда не формирует путь FS.
5. Полная распаковка/декодирование больших файлов в RAM запрещены.
6. Карантин не отдаётся наружу; release — явное admin-действие с аудитом.
7. Структурные проверки обязательны независимо от антивируса.
8. Обновление политик — settings + аудит + событие; молчаливое ослабление запрещено; off в production запрещён.
