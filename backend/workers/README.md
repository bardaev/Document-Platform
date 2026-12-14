# Worker base image (этап 1)

Воспроизводимый образ с инструментами конвертации для будущих семейств Worker
(этап 6+). **На этапе 1 не содержит** Celery-приложения, задач и sandbox-runner —
команда по умолчанию выполняет реальную самопроверку инструментов
(`worker-tools-check`, JSON-манифест версий, ненулевой exit при отсутствии
инструмента). Образ не является фиктивным Worker: он не имитирует приём задач.

## Состав инструментов (зафиксированные версии)

| Инструмент | Версия | Источник |
|------------|--------|----------|
| LibreOffice (writer/calc/impress) | 4:26.8.3.1-0+deb13u1 | apt trixie (pin) |
| Pandoc | 3.1.11.1+ds-2 | apt trixie (pin) |
| qpdf | 12.2.0-1 | apt trixie (pin) |
| Poppler (pdfinfo/pdftoppm/pdffonts) | 25.03.0-5+deb13u4 | apt trixie (pin) |
| MuPDF (mutool) | 1.25.1+ds1-6+deb13u1 | apt trixie (pin) |
| OCRmyPDF | 17.15.1 | pip venv /opt/ocrmypdf (exact pin) |
| Tesseract (+rus/eng) | 5.5.0-1+b1 / 1:4.1.0-2 | apt trixie (pin) |
| libvips (vips/vipsthumbnail) | 8.16.1-1+deb13u2 | apt trixie (pin) |
| ImageMagick (`magick`, IM7) | 8:7.1.1.43+dfsg1-1+deb13u15 | apt trixie (pin) |
| Ghostscript | 10.05.1~dfsg-1+deb13u3 | apt trixie (pin) |
| veraPDF | 1.30.4 | installer zip, sha256 `04415ef3…dcc23` |
| Java (для veraPDF) | openjdk-21-jre-headless 21.0.13.1+2-1~deb13u1 | apt trixie (pin) |
| restic | 0.20.0 | GitHub release binary, sha256 `0ccd9fa7…107f7` (сверен с официальным SHA256SUMS) |
| Базовый образ | debian:trixie-slim | digest `sha256:ab3b3c8c…575d` |

## Политика пиннинга и ограничения (честно)

- Базовый образ запиннен по **digest**.
- Прямые apt-пакеты запиннены точными версиями trixie. **Ограничение:** точечные
  security-обновления Debian меняют суффиксы версий (`-deb13uX`); при исчезновении
  запинненной версии сборка падает (fail-closed) — это сигнал осознанно обновить
  пины и манифест вместе. Транзитивные apt-зависимости не пиннятся поимённо, но
  **полностью записываются в манифест** при сборке и сверяются infra-тестом.
- Для полной побитовой воспроизводимости при необходимости используется
  `snapshot.debian.org` с фиксированной датой (задокументированный путь; не
  включён по умолчанию из-за скорости зеркала).
- pip-пакеты (OCRmyPDF и зависимости) фиксируются точной версией OCRmyPDF;
  транзитивные pip-зависимости разрешаются на момент сборки и фиксируются в
  манифесте (`pip freeze` venv можно добавить в манифест на этапе 6).
- restic/veraPDF загружаются по URL релиза с проверкой sha256 до установки.

## Проверка установленных инструментов

```bash
docker build -t document-platform/worker:0.1.0 -f backend/workers/Dockerfile backend/workers
docker run --rm document-platform/worker:0.1.0                 # JSON-манифест, exit 0
docker run --rm --entrypoint id document-platform/worker:0.1.0 # uid=10001 (не root)
docker run --rm --network none --cap-drop ALL --security-opt no-new-privileges:true \
    document-platform/worker:0.1.0                             # работает без сети/привилегий
```

Манифест, запечённый в образ: `/opt/worker-tools/manifest.json`.
Ожидаемый манифест в репозитории: `tools-manifest.expected.json` (сверяется
`tests/infra/test_worker_image.py`). Обновление версий = осознанное изменение
пинов Dockerfile + перегенерация expected-манифеста + запись в CHANGELOG.

## Безопасность

- Пользователь `document-platform` uid/gid **10001**, не root.
- `no-new-privileges`, `cap_drop ALL` совместимы с образом (проверено тестом).
- Docker socket не монтируется; публичного сетевого доступа нет (internal-сеть
  compose, `internal: true`).
- Каталоги `/srv/document-platform/{work,metadata,logs}` подготовлены под будущие
  bind-mounts; runtime-изоляция (read_only + tmpfs) задаётся compose на этапе 6.