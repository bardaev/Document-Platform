# PLUGIN_SDK.md — Plugin SDK и система плагинов

Версия: 1.0 (ЭТАП 0). Принцип Plugin-first: все конвертеры — плагины; ядро не содержит format-specific логики. Реализация SDK — этап 9, Registry — этап 10, встроенные плагины — этапы 12–17. Код ниже — иллюстративный контракт, не исполняемые модули.

---

## 1. Модель

- Плагин — пакет с манифестом, декларацией capabilities и точкой входа. Исполняется **только в Worker-sandbox** отдельным процессом; в API-процессе код плагина не исполняется никогда.
- Встроенные плагины (`plugins/` в репозитории) проходят тот же контракт, что и внешние: единый SDK, единая изоляция, единые тесты.
- Регистрация/активация — явные действия администратора; непроверенный код не исполняется (инвариант 7 PROJECT.md).

## 2. Структура пакета плагина

```
my-converter-1.2.0/
├── manifest.json          # обязательный, валидируется SDK
├── plugin/                # код плагина (Python-пакет)
│   ├── __init__.py
│   └── converter.py       # entrypoint: класс ConverterPlugin
├── resources/             # шрифты, reference-docs, профили (опционально)
├── tests/                 # golden-тесты плагина (обязательны для verified-пар)
└── CHANGELOG.md
```

Поставка: архив (tar.gz/zip) или каталог; при установке вычисляется SHA256 пакета и фиксируется в `plugin_versions.sha256`.

## 3. Манифест (manifest.json)

```json
{
  "schema_version": 1,
  "name": "office-libreoffice",
  "version": "1.0.0",
  "sdk_version": ">=1.0,<2.0",
  "display_name": "LibreOffice Converter",
  "description": "Office-документы через headless LibreOffice",
  "entrypoint": "plugin.converter:OfficeConverter",
  "engine": {"binary": "soffice", "min_version": "7.6"},
  "capabilities": [
    {"from": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
     "to": "application/pdf",
     "profiles": ["fidelity_first", "editable", "archival", "compact"],
     "operations": ["convert"]}
  ],
  "resource_class": {"family": "office", "ram_bytes": 4294967296, "cpu_cores": 2,
                      "disk_multiplier": 2.0, "timeout_soft_s": 300, "timeout_hard_s": 600},
  "permissions": {"network": false, "workdir": true, "tmp": true},
  "quality_hooks": ["structural", "mime", "visual_regression"],
  "verified_pairs": [],
  "health_check": {"type": "binary_version", "command": "soffice --version"}
}
```

Правила:

- `name` — уникальный slug; `version` — semver; `sdk_version` — диапазон совместимости.
- `capabilities` — единственный источник матрицы Router; `verified_pairs` заполняется только после golden-тестов (Registry обновляет по результатам CI/этапа).
- `permissions.network=false` по умолчанию; `true` допускается только для адаптеров внутренних сервисов (ONLYOFFICE) с явным указанием хоста в манифесте и одобрением админа.
- Манифест валидируется JSON-схемой SDK при установке; невалидный → отказ, пакет не сохраняется.
- `resource_class.ram_bytes/cpu_cores` — защитные per-job максимумы и оценка для прогноза динамического бюджета (D-042); фактическая параллельность и бюджет платформы динамические, не фиксированные.

## 4. SDK Python API (контракт)

Пакет `document_platform_sdk` (этап 9):

```python
class ConversionContext:
    job_id: str
    workdir: Path            # единственный доступный каталог (fs-jail)
    input_files: list[InputFile]   # path (read-only link), sha256, size, mime
    target_format: str
    profile: str             # fidelity_first | editable | archival | compact
    options: dict            # валидированные опции плагина
    params: dict             # параметры профиля от QA
    timeout_soft_s: int
    cancel_event: CancelToken  # cooperative cancellation
    logger: StructuredLogger   # job_id во всех записях
    report_progress: Callable[[int, str], None]  # ≤1/с, троттлинг на стороне runner

class ConversionResult:
    outputs: list[OutputFile]   # пути в workdir/output, предполагаемый mime
    metadata: dict              # страницы, шрифты, предупреждения
    warnings: list[QualityWarning]

class ConverterPlugin(ABC):
    def capabilities(self) -> list[Capability]: ...
    def validate_input(self, ctx: ConversionContext) -> None: ...   # бросает ValidationError
    def convert(self, ctx: ConversionContext) -> ConversionResult: ...
    def health(self) -> HealthStatus: ...
    def cleanup(self, ctx: ConversionContext) -> None: ...          # вызывается всегда
```

Ошибки SDK (маппятся на классы TASK_QUEUE.md §6): `ValidationError`, `UnsupportedError`, `TransientError`, `ResourceError`, `PermanentError`, `CancelledError`. Плагин не ловит и не скрывает системные исключения runner-а.

Запреты для плагина: прямой доступ к БД/Redis/сети/чужим каталогам; чтение секретов; изменение входных файлов; исполнение кода вне sandbox; обращение к API платформы (всё через Context).

## 5. Протокол исполнения (runner ↔ plugin)

1. Worker получает задачу, создаёт workdir, готовит `context.json` (без секретов; пути только внутри workdir).
2. Runner запускает **отдельный процесс**: `python -m document_platform_sdk.host <workdir>/context.json` с rlimits/cgroup/uid jail; entrypoint берётся из манифеста.
3. Плагин пишет результаты в `workdir/output/` и `workdir/result.json` (ConversionResult + warnings).
4. Прогресс/отмена: host-процесс читает `workdir/control.json` (cancel flag) и пишет `progress.json`; runner транслирует в Job Manager (троттлинг).
5. Exit codes: 0 успех; 10 validation; 11 unsupported; 12 transient; 13 resource; 14 permanent; 15 cancelled; иной/сигнал → crash (permanent/transient по классификации).
6. Runner проверяет result.json по схеме, сверяет outputs, передаёт в QA и promote. Таймаут hard → kill процесс-группы.

Файловый протокол выбран вместо RPC: проще изоляция (никаких сокетов), переживает crash, легко тестируется.

## 6. Sandbox и изоляция (D-012)

| Механизм | Применение |
|----------|------------|
| Отдельный процесс | код плагина не в процессе Worker-Python |
| fs-jail | cwd/chroot-available: только workdir задачи; объекты — read-only hardlink входа; запрет выхода по путям (валидация путей runner-ом) |
| rlimits | RLIMIT_AS (RAM семейства), RLIMIT_CPU, RLIMIT_NPROC (напр. 64), RLIMIT_FSIZE (лимит результата), RLIMIT_CORE=0 |
| cgroups v2 | при делегировании subtree — дочерняя cgroup задачи (memory.max, cpu.max, pids.max); иначе контейнерные лимиты + rlimits (RESOURCE_MANAGEMENT.md §6) |
| network | по умолчанию none (unshare/netns при возможности; иначе запрет на уровне конфигурации инструмента + отсутствие маршрутов); исключение ONLYOFFICE — внутренняя сеть |
| uid | отдельный непривилегированный uid плагина при возможности (non-root контейнер) |
| таймауты | soft → SIGTERM группы, hard → SIGKILL |
| env | минимальный whitelist; секреты не передаются |

Seccomp/landlock — усиление после v1 (отдельный ADR, не обязательный стек v1).

## 7. Lifecycle плагина

```mermaid
stateDiagram-v2
    [*] --> installed: upload + verify (admin)
    installed --> active: activate (canary ok)
    installed --> quarantined: verify/health fail
    active --> disabled: disable (admin)
    disabled --> active: activate
    active --> installed: update staged (новая версия installed)
    disabled --> [*]: uninstall
    quarantined --> [*]: uninstall
```

- **install**: загрузка пакета (admin) → SHA256 → валидация манифеста SDK → статические проверки (запрет сетевых вызовов на этапе установки, отсутствие обфускации — checklist §9) → запись `plugins/plugin_versions(status=installed)` → аудит + событие. Код на этом этапе **не исполняется**.
- **activate**: canary-задача (тестовый конверт из корпуса) в sandbox → health ok → `active_version_id` переключается транзакционно → capabilities обновляются в Registry → событие.
- **disable**: новые задачи не маршрутизируются; текущие завершаются; событие.
- **update**: staged — новая версия installed рядом со старой; canary; явное подтверждение admin; переключение; rollback = переключение на предыдущую версию (UPDATE_MANAGEMENT.md §5).
- **uninstall**: только disabled; пакет удаляется из plugin store; история версий/аудит сохраняется.
- **quarantined**: crash/health-fail → автоматическая изоляция версии + alert; повторная активация только после разбора.

## 8. Версионирование и совместимость

- SDK semver; манифест объявляет диапазон `sdk_version`. Runner отказывает в загрузке несовместимых версий (permanent, alert).
- Capability-эволюция аддитивна; удаление пары — minor с депрекацией; breaking контракта SDK — major + миграционный гайд.
- Версии плагинов запиннены в репозитории/деплое; «latest» в production запрещён.

## 9. Security checklist установки (обязателен)

1. SHA256 пакета совпадает с заявленным админом.
2. Манифест валиден; permissions минимальны; network=false (или явное исключение).
3. Пакет не содержит бинарников без декларации `engine.binary` (все внешние бинарники — из проверенного образа).
4. Нет обращений к сети/БД/секретам в коде плагина (статический просмотр + sandbox-поведение canary).
5. Canary в sandbox с мониторингом (попытки выхода за workdir, сетевые вызовы) — успешен и чист.
6. Явное подтверждение администратора; аудит установки/активации.

## 10. Встроенные плагины v1

| Плагин | Семейство | Этап | Статус |
|--------|-----------|------|--------|
| office-libreoffice | office | 12 | обязательный |
| pdf-core (qpdf/Poppler/MuPDF) | pdf | 13 | обязательный |
| pandoc-text | text | 14 | обязательный |
| image-core (libvips/ImageMagick) | image | 15 | обязательный |
| ocr-core (OCRmyPDF/Tesseract) | ocr | 16 | обязательный |
| office-onlyoffice | office | 17 | необязательный адаптер |

## 11. Тестирование плагинов

- SDK test harness (этап 9): локальный запуск плагина в sandbox на фикстурах без платформы.
- Golden-тесты обязательны для каждой заявленной пары: входной корпус, ожидаемый результат/толерантности, Quality Report (TESTING.md §5).
- `verified_pairs` обновляется только по результатам тестов; Registry/API/UI не показывают неподтверждённые пары как доступные.
- Chaos-тесты плагина: crash, зависание, попытка выхода из jail, OOM — runner должен классифицировать и восстановиться (этап 21).

## 12. Пример минимального плагина (иллюстрация)

```python
from document_platform_sdk import ConverterPlugin, ConversionContext, ConversionResult, TransientError, CancelledError, OutputFile

class HelloConverter(ConverterPlugin):
    def capabilities(self):
        return [{"from": "text/plain", "to": "text/html",
                 "profiles": ["fidelity_first", "editable", "compact"], "operations": ["convert"]}]

    def convert(self, ctx: ConversionContext) -> ConversionResult:
        src = ctx.input_files[0].path
        out = ctx.workdir / "output" / (src.stem + ".html")
        ctx.report_progress(10, "convert")
        # ... детерминированная конвертация через декларированный инструмент ...
        if ctx.cancel_event.is_set():
            raise CancelledError()
        return ConversionResult(outputs=[OutputFile(path=out, mime="text/html")], metadata={}, warnings=[])
```

Пример не является реализацией: реальные плагины создаются на этапах 12–17 с golden-тестами.
