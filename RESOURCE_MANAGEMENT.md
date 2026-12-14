# RESOURCE_MANAGEMENT.md — Управление ресурсами

Версия: 1.1 (ЭТАП 0, уточнения 2026-12-14). Принцип Resource-aware. Все стартовые параметры — **предварительные** (64 GB / 8 ядер — расчётный профиль, Q-007/D-040), подлежат подтверждению/корректировке нагрузочным тестированием (этап 21) и подбору под фактический хост при развёртывании; это не гарантированные/окончательные значения.

Целевая конфигурация включает ClamAV (required fail-closed, Q-006) и veraPDF (валидатор PDF/A, Q-004); их потребление учтено в базовом бюджете (§3.1).

---

## 1. Трёхуровневая модель лимитов

```
Уровень 1: Хост / глобальные ограничения (резерв ОС и инфраструктуры, disk, PSI)
Уровень 2: Worker-контейнер семейства (Docker limits → cgroups v2 контейнера)
Уровень 3: Отдельная задача / sandbox плагина (rlimits + дочерняя cgroup при делегировании)
```

Компоненты: **Resource Manager** (сбор/метрики/лимиты), **Admission Controller** (приём), **Resource Scheduler** (диспетчеризация и динамическая параллельность). Обнаружение перегрузок — по PSI/cgroups/disk/очередям.

## 2. Глобальные ограничения (хост)

| Ресурс | Ограничение по умолчанию | Действие при нарушении |
|--------|--------------------------|------------------------|
| RAM | резерв ОС + page cache ≥ 8 GB (64 GB хост); суммарные лимиты контейнеров ≤ RAM − резерв | mem PSI full > порога → пауза dispatch тяжёлых семейств |
| CPU | суммарная quota контейнеров может превышать ядра (осознанная oversubscription); балансировка через PSI | cpu some avg10 > 70% (60 с) → снижение effective concurrency |
| Disk (том хранилища) | свободно ≥ max(20 GiB, 10%) для приёма; < 5% — emergency | block uploads/jobs; emergency: пауза dispatch + alert |
| Disk (том backups) | отдельная квота/том; retention не даёт переполнить; offsite — отдельное хранилище (D-041) | retention cleanup; alert |
| Network | публичен только Caddy 80/443; sandbox без сети (исключения: ONLYOFFICE internal, restic offsite-хост); лимит одновременных отдач на пользователя (4) | 429 на превышение |
| Processes | pids.max контейнера 512; на задачу 128 | fork-bomb → kill задачи, permanent alert |
| Swap | допускается небольшой swap (4–8 GB) как буфер, не как рабочая память | swap usage > 50% → предупреждение, снижение concurrency |

## 3. Лимиты Worker-пулов (уровень 2)

Предварительный профиль для **64 GB RAM / 8 ядер** (требование зафиксировано; D-011 добавляет text-пул; параметры per-task не менялись уточнениями):

| Семейство | Concurrency (задач) | RAM на задачу | RAM контейнера | CPU на задачу | CPU контейнера | Timeout soft/hard (с) | Max вход |
|-----------|--------------------:|--------------:|---------------:|--------------:|---------------:|----------------------:|---------:|
| office | 2 | 4 GB | 9.5 GB | 2 ядра | 4 | 300 / 600 | 512 MiB |
| pdf | 2 | 2 GB | 5 GB | 2 ядра | 4 | 120 / 300 | 2 GiB |
| ocr | 1 | 6 GB | 7.5 GB | 4 ядра | 4 | 1800 / 3600 | 1 GiB |
| image | 2 | 2 GB | 4.5 GB | 2 ядра | 4 | 60 / 120 | 256 MiB |
| text (Pandoc, D-011; предварительно) | 2 | 1 GB | 2.5 GB | 1 ядро | 2 | 120 / 240 | 64 MiB |
| maintenance | 2 | 512 MB | 1.5 GB | 0.5 | 1 | 3600 / 3900 | — |

RAM контейнера = concurrency × RAM задачи + overhead. Overhead включает Python-процесс Worker, runner, буферы и **пиковое потребление veraPDF** (JRE CLI, `-Xmx512m`, RLIMIT_AS 768 MB) для office/pdf/ocr, где выполняется PDF/A-валидация; для maintenance — restic offsite-задачу (`GOMEMLIMIT=768MiB`). Разбивка overhead: office 1.5 GB (1.0 worker + 0.5 veraPDF), pdf 1.0 (0.5 + 0.5), ocr 1.5 (1.0 + 0.5), image 0.5, text 0.5, maintenance 0.5 (restic). Сумма: задачи 25 GB + overhead 5.5 GB = **30.5 GB** worker-контейнеров. veraPDF/restic **не выделяются отдельной строкой хоста** — они учтены внутри контейнеров (без двойного учёта).

Concurrency контейнера Celery равна базовой; **фактическую параллельность регулирует Scheduler** (Celery pool runtime не масштабируется вниз надёжно — поэтому гейт на dispatch, §8).

### 3.1 Бюджет RAM: базовый (целевой) и полный режимы (64 GB)

Инфраструктура и резервы:

| Компонент | Лимит RAM | Режим |
|-----------|----------:|-------|
| PostgreSQL (shared_buffers 1 GB + work/пулы) | 4 GB | базовый |
| Redis (broker+cache, maxmemory 768 MB + overhead) | 1 GB | базовый |
| API (uvicorn workers=2, пул БД, relay, WS) | 2 GB | базовый |
| tusd | 512 MB | базовый |
| Caddy | 256 MB | базовый |
| scheduler (beat) | 256 MB | базовый |
| **ClamAV (целевой, required fail-closed, D-017)** | **2 GB** | **базовый** |
| veraPDF (JRE CLI) | учтён в overhead worker-контейнеров (§3) | базовый |
| restic (offsite) | учтён в maintenance-контейнере (§3) | базовый |
| ONLYOFFICE (optional, выключен до подтверждения лицензии) | 4 GB | полный |
| otel-collector (optional) | 512 MB | полный |
| **ОС + page cache (резерв, не отдаётся контейнерам)** | **≥ 8 GB** | оба |

Сводный бюджет (без двойного учёта):

| Режим | Worker-контейнеры | Инфраструктура | ClamAV | Резерв ОС | Итого зарезервировано | Запас до 64 GB |
|-------|------------------:|---------------:|-------:|----------:|----------------------:|---------------:|
| **Базовый (целевой)** | 30.5 GB | 8 GB | 2 GB | 8 GB | **48.5 GB** | **15.5 GB** |
| **Полный (все optional)** | 30.5 GB | 8 GB | 2 GB | 8 GB | **53 GB** (+ONLYOFFICE 4 +otel 0.5) | **11 GB** |

Запас — page cache и всплески. Инфраструктура 8 GB = 4+1+2+0.5+0.25+0.25. ClamAV и veraPDF входят в базовый целевой режим (Q-006/Q-004); поэтому снижение concurrency при их включении НЕ требуется. Настройка `resources.optional_pressure` (уменьшение effective concurrency office/ocr на 1) применяется только при включении **ONLYOFFICE/otel-collector** (полный режим).

CPU-ориентир: 8 ядер / 16 потоков (предварительно). Сумма quota (19) > ядер — oversubscription осознанна: все семейства редко активны одновременно; contention разруливается PSI-регулированием. На хостах с меньшим CPU quota масштабируются (§10). Фактические характеристики хоста определяются при развёртывании (Q-007).

## 4. Лимиты отдельных задач (уровень 3)

| Измерение | Механизм | Значения |
|-----------|----------|----------|
| RAM | RLIMIT_AS + cgroup memory.max (при делегировании) | по семейству (§3); OOM-kill дочернего процесса → transient retry |
| CPU | RLIMIT_CPU + cgroup cpu.max | quota = cores × period; soft/hard timeout |
| Execution Time | soft timeout → SIGTERM группы; hard → SIGKILL | таблица §3 |
| Processes | RLIMIT_NPROC=64; cgroup pids.max=128 | fork-bomb защита |
| File Size (вход) | per-family cap (§3) + глобальный upload cap 5 GiB | validation/admission |
| File Size (выход) | RLIMIT_FSIZE = min(вход × 4, 10 GiB) | превышение → resource error |
| Disk (work) | оценка вход × disk_multiplier × 1.2 при admission; квота workdir | отказ при нехватке |
| Network | sandbox: none; ONLYOFFICE-адаптер: только внутренний хост; restic: только offsite-хост | нарушение → kill + permanent alert |
| Concurrency | effective_concurrency(family) от Scheduler | §8 |
| PDF/A-валидация | veraPDF CLI `-Xmx512m`, RLIMIT_AS 768 MB | учтено в overhead контейнера (§3) |

## 5. Linux cgroups v2

- Хост: cgroups v2 (unified hierarchy) — требование развёртывания (DEPLOYMENT.md §2). Docker создаёт cgroup контейнера: `memory.max`, `cpu.max`, `pids.max` из compose-лимитов.
- **Делегирование для per-task cgroup**: контейнеру Worker передаётся делегированный subtree (`cgroupns=private`, монтирование `/sys/fs/cgroup` rw внутри namespace, `cgroup.subtree_control` +memory +cpu +pids). Resource Manager создаёт дочернюю cgroup на задачу: `task.slice/job-<id>` с memory.max/cpu.max/pids.max из resource_class.
- Если делегирование недоступно (старое ядро/окружение) — **fallback**: контейнерные лимиты + rlimits + concurrency-гейт; точность per-task изоляции снижается (задача может вытеснить соседа по пулу до лимита контейнера). Режим фиксируется в `system/resources` (`isolation_mode: cgroup_delegated | rlimits_fallback`) и логируется при старте (D-012).
- Чтение метрик: `memory.current`, `memory.peak`, `memory.events` (oom/oom_kill), `cpu.stat`, `pids.current`, `/proc/pressure/{cpu,memory,io}` (PSI хоста и cgroup).
- Ядро ≥ 5.13 рекомендовано (PSI в cgroups, зрелый delegation).

## 6. Docker resource limits (иллюстративно; создаётся на этапе 1/22)

```yaml
# фрагмент deploy/compose.yml — иллюстрация, не рабочий файл
services:
  worker-office:
    image: document-platform/worker:${VERSION}
    command: celery -A workers.celery_app worker -Q office -c 2 --prefetch-multiplier=1
    deploy:
      resources:
        limits: {memory: 9.5G, cpus: "4.0", pids: 512}
        reservations: {memory: 2G}
    cgroup: private            # при поддержке делегирования
    read_only: true            # rootfs; rw только work/objects-через-storage
    security_opt: ["no-new-privileges:true"]
    cap_drop: ["ALL"]
    networks: [internal]       # без публикующихся портов
```

Аналогично pdf (5G/4, -c 2), ocr (7.5G/4, -c 1), image (4.5G/4, -c 2), text (2.5G/2, -c 2), maintenance (1.5G/1, -c 2, включает restic). postgres/redis/api/tusd/clamav — свои лимиты по §3.1. Все сервисы во внутренней сети; порты наружу — только caddy 80/443.

## 7. Admission Control

Проверки **при приёме** (API) и повторно **перед стартом** (Worker):

Upload (`check_upload`):
1. Аутентификация и квота пользователя (`quota.user_bytes`).
2. declared_size ≤ глобальный cap и per-family cap (по заявленному типу; окончательно — после сканирования).
3. Disk free ≥ max(20 GiB, 10%) + declared_size × 1.5 (staging + promote запас).
4. Активные загрузки пользователя < 4; суммарные staging-байты < лимита.
5. **ClamAV required**: при недоступности clamd новые загрузки отклоняются (503 `admission_rejected`, fail-closed, D-017).
→ отказ: 429 `quota_exceeded` / 503 `admission_rejected` + `Retry-After` (оценка по drain rate).

Job (`check_job`):
1. Вход ready (прошёл обязательные проверки, включая ClamAV в required-режиме), размер ≤ per-family cap.
2. Оценка work-диска: размер × disk_multiplier × 1.2 ≤ свободно.
3. family: running < effective_concurrency ИЛИ queue_depth < cap (500) — иначе 503/429.
4. Память: семейство не на паузе (mem PSI), swap не перегружен.
5. Приоритет не обходит admission (высокий приоритет ждёт в очереди, а не нарушает лимиты).

Решения логируются (sample `admission`), отказы — событие `system.resource_alert` при повторяемости.

## 8. Resource Scheduler и динамическая параллельность

Цикл (10 с):

1. Прочитать PSI (avg10/avg60), cgroup memory.current/max по пулам, disk free, queue depths (PG), running per family.
2. Вычислить `effective_concurrency(family)`:
   - старт = базовая (§3);
   - cpu some avg10 > 70% в течение 60 с → −1 самому нагруженному семейству (min 1);
   - mem full avg10 > 10% → пауза dispatch ocr/office (самые ёмкие);
   - io full avg10 > 20% → −1 pdf/image (рендер/запись);
   - disk < 10% → пауза приёма новых задач всех семейств;
   - полный режим (ONLYOFFICE/otel включены) → optional_pressure −1 office/ocr;
   - восстановление: показатель ниже порога 5 мин (гистерезис) → +1 шаг до базовой.
3. Диспетчеризация: из `queued` (и наступивших `retrying`) выбрать по `priority DESC, created_at`, чередуя пользователей; поставить Celery-задачу, отметить dispatch.
4. Изменения effective_concurrency персистятся (`settings`/`resource_state`) и публикуются событием `system.resource_alert`/`system.settings_changed`; страница System Resources показывает базу, effective, причину.

Scheduler не меняет статусы задач (только Job Manager). Гейт на dispatch + повторный admission в Worker = двойная защита от перегрузки.

## 9. Обнаружение перегрузок

| Сигнал | Порог (default) | Реакция |
|--------|-----------------|---------|
| PSI cpu some avg10 | > 70%, 60 с | concurrency −1, alert warning |
| PSI memory full avg10 | > 10% | пауза ocr/office, alert error |
| cgroup memory.events oom_kill | > 0 | transient retry задачи, alert; при повторе — снижение concurrency семейства |
| Disk free | < 10% / < 5% | block uploads+dispatch / emergency pause + alert critical |
| Queue depth | > 500 на семейство | 429 на новые задачи, alert |
| Dispatch latency (created→started) | p95 > 120 с | alert warning (очередь не дренируется) |
| Lease expirations | > 3 за 5 мин | alert critical (Worker нестабилен), Recovery sweep |
| Swap usage | > 50% | предупреждение, concurrency −1 |
| **ClamAV недоступен (required)** | health fail | **fail-closed: загрузки 503, файлы quarantined, конвертация запрещена; alert critical; rescan после восстановления** (D-017) |
| ONLYOFFICE недоступен | health fail | fallback на LibreOffice (CONVERSION_ENGINE), alert warning |
| Offsite-бэкап lag/fail | > 36 ч / ошибка | alert critical (локальные наборы продолжают создаваться), retry (D-041) |

Alerts → Notification Manager (admin) + WS system-канал + OTel метрики. Все пороги — settings (admin API).

## 10. Масштабирование профиля под другой сервер

Формула (предварительная, проверяется нагрузкой): `scale = RAM_host / 64 GB`; concurrency = max(1, floor(base × scale)); RAM задачи не уменьшается ниже минимума инструмента (office ≥ 3 GB, ocr ≥ 4 GB). ClamAV (2 GB) и резерв ОС сохраняются; при нехватке RAM на малых хостах ClamAV required может быть заменён режимом on (fail-closed processing) с явным ADR/подтверждением, но не off в production.

Пример **16 GB** (предварительно, требует теста): office 1×3 GB (контейнер 3.5G), pdf 1×1.5 GB (2G), ocr 1×4 GB (4.5G, по умолчанию выключен настройкой), image 1×1 GB (1.5G), text 1×0.5 GB (1G), maintenance 1×0.5 GB (1G); инфраструктура ≈ 5 GB; ClamAV 2 GB; ОС резерв 2 GB. Пример **32 GB**: office 2×4, pdf 1×2, ocr 1×6, image 1×2, text 1×1 (+ ClamAV 2 GB, ОС ≥ 4 GB).

Профиль переключается settings `resources.profile` (preset: `64gb`, `32gb`, `16gb`, `custom`); смена — admin API + аудит + событие; применяется Scheduler без перезапуска (контейнерные лимиты — через compose/перезапуск, документировано в UPDATE_MANAGEMENT.md). Фактический хост определяется при развёртывании (Q-007).

## 11. Измерения и нагрузочная проверка (этап 21)

- Метрики на задачу: peak RSS (cgroup memory.peak), CPU time, длительность p50/p95, disk I/O, размер work; отдельно peak veraPDF/restic.
- Сценарии locust (D-025): mixed load по семействам на профиле; отдельные пики office/ocr; большие файлы (1–2 GiB pdf); batch 100; длительная стабильность 2 ч; окно offsite-бэкапа под нагрузкой.
- Критерии подтверждения профиля: нет OOM-kill при базовой concurrency; p95 длительности в пределах soft timeout; PSI в порогах; очередь дренируется; восстановление после пика без вмешательства; бюджет базового/полного режимов сходится с фактическим потреблением.
- Результат: уточнённые значения в settings + отчёт в CHANGELOG/DECISIONS (изменение профиля — ADR).

## 12. Наблюдаемость ресурсов

- Sample каждые 5 с → `resource_samples` (raw 7 дней, hourly 90 дней).
- WS `system.resource_sample` (≤1/2 с) для живых графиков System Resources; REST history для диапазонов.
- OTel метрики: cpu, mem, disk, psi, queue_depth, effective_concurrency, admission_rejects, oom_kills, task_duration histograms.
- Страницы: System Overview (здоровье), System Resources (графики, лимиты, effective concurrency, admission-состояние, алерты) — FRONTEND.md §8–9.

## 13. Ключевые settings (иллюстративно)

```
resources.profile = "64gb"          # предварительный; фактический хост — при развёртывании
resources.family.office = {concurrency:2, ram_per_task_gb:4, cpu_cores:2, timeout_soft:300, timeout_hard:600, max_input_mb:512}
resources.family.ocr    = {concurrency:1, ram_per_task_gb:6, cpu_cores:4, timeout_soft:1800, timeout_hard:3600, max_input_mb:1024}
resources.admission.disk_min_free_gb = 20
resources.admission.disk_min_free_pct = 10
resources.admission.queue_depth_cap = 500
resources.psi.cpu_some_threshold = 70
resources.psi.mem_full_threshold = 10
resources.isolation.mode = "auto"   # cgroup_delegated | rlimits_fallback
resources.optional_pressure = true  # применяется только при ONLYOFFICE/otel (полный режим)
security.clamav.mode = "required"   # целевой fail-closed; off запрещён в production
security.verapdf.enabled = true     # целевой optional-валидатор PDF/A
quota.user_bytes = null             # Personal Server: безлимит
```

Изменение — только admin API, с валидацией диапазонов, аудитом и событием. Значения по умолчанию синхронизированы с PROJECT.md §7.
