# RESOURCE_MANAGEMENT.md — Управление ресурсами

Версия: 1.0 (ЭТАП 0). Принцип Resource-aware. Все стартовые параметры — **предварительные**, подлежат подтверждению/корректировке нагрузочным тестированием (этап 21); это не гарантированные значения.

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
| Disk (том backups) | отдельная квота/том рекомендован; retention не даёт переполнить | retention cleanup; alert |
| Network | публичен только Caddy 80/443; sandbox без сети; лимит одновременных отдач на пользователя (4) | 429 на превышение |
| Processes | pids.max контейнера 512; на задачу 128 | fork-bomb → kill задачи, permanent alert |
| Swap | допускается небольшой swap (4–8 GB) как буфер, не как рабочая память | swap usage > 50% → предупреждение, снижение concurrency |

## 3. Лимиты Worker-пулов (уровень 2)

Стартовый профиль для **64 GB RAM** (требование зафиксировано; D-011 добавляет text-пул):

| Семейство | Concurrency (задач) | RAM на задачу | RAM контейнера | CPU на задачу | CPU контейнера | Timeout soft/hard (с) | Max вход |
|-----------|--------------------:|--------------:|---------------:|--------------:|---------------:|----------------------:|---------:|
| office | 2 | 4 GB | 9 GB | 2 ядра | 4 | 300 / 600 | 512 MiB |
| pdf | 2 | 2 GB | 4.5 GB | 2 ядра | 4 | 120 / 300 | 2 GiB |
| ocr | 1 | 6 GB | 7 GB | 4 ядра | 4 | 1800 / 3600 | 1 GiB |
| image | 2 | 2 GB | 4.5 GB | 2 ядра | 4 | 60 / 120 | 256 MiB |
| text (Pandoc, предложено D-011) | 2 | 1 GB | 2.5 GB | 1 ядро | 2 | 120 / 240 | 64 MiB |
| maintenance | 2 | 512 MB | 1 GB | 0.5 | 1 | 3600 / 3900 | — |

RAM контейнера = concurrency × RAM задачи + ~10–15% overhead (Python-процесс Worker, runner, буферы). Concurrency контейнера Celery равна базовой; **фактическую параллельность регулирует Scheduler** (Celery pool runtime не масштабируется вниз надёжно — поэтому гейт на dispatch, §7).

### 3.1 Резерв инфраструктуры и ОС (64 GB)

| Компонент | Лимит RAM |
|-----------|----------:|
| PostgreSQL (shared_buffers 1 GB + work/пулы) | 4 GB |
| Redis (broker+cache, maxmemory 768 MB + overhead) | 1 GB |
| API (uvicorn workers=2, пул БД, relay, WS) | 2 GB |
| tusd | 512 MB |
| Caddy | 256 MB |
| scheduler (beat) | 256 MB |
| ClamAV (optional, включён) | 2 GB |
| ONLYOFFICE (optional, включён) | 4 GB |
| otel-collector (optional) | 512 MB |
| **ОС + page cache (резерв, не отдаётся контейнерам)** | **≥ 8 GB** |

Бюджет: worker-контейнеры ≈ 28.5 GB + инфраструктура ≈ 8.5 GB (без optional) / ≈ 15 GB (с optional) + резерв ОС 8 GB ⇒ ≈ 45–51.5 GB ≤ 64 GB. Запас ~12–19 GB — page cache и всплески. При включении optional-компонентов Scheduler уменьшает effective concurrency office/ocr на 1 (настройка `resources.optional_pressure`).

CPU-ориентир: 8 ядер / 16 потоков. Сумма quota (19) > ядер — oversubscription осознанна: все семейства редко активны одновременно; contention разруливается PSI-регулированием. На хостах с меньшим CPU quota масштабируются (§10).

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
| Network | sandbox: none; ONLYOFFICE-адаптер: только внутренний хост | нарушение → kill + permanent alert |
| Concurrency | effective_concurrency(family) от Scheduler | §7 |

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
        limits: {memory: 9G, cpus: "4.0", pids: 512}
        reservations: {memory: 2G}
    cgroup: private            # при поддержке делегирования
    read_only: true            # rootfs; rw только work/objects-через-storage
    security_opt: ["no-new-privileges:true"]
    cap_drop: ["ALL"]
    networks: [internal]       # без публикующихся портов
```

Аналогично pdf (4.5G/4), ocr (7G/4, -c 1), image (4.5G/4, -c 2), text (2.5G/2, -c 2), maintenance (1G/1, -c 2). postgres/redis/api/tusd — свои лимиты по §3.1. Все сервисы во внутренней сети; порты наружу — только caddy 80/443.

## 7. Admission Control

Проверки **при приёме** (API) и повторно **перед стартом** (Worker):

Upload (`check_upload`):
1. Аутентификация и квота пользователя (`quota.user_bytes`).
2. declared_size ≤ глобальный cap и per-family cap (по заявленному типу; окончательно — после сканирования).
3. Disk free ≥ max(20 GiB, 10%) + declared_size × 1.5 (staging + promote запас).
4. Активные загрузки пользователя < 4; суммарные staging-байты < лимита.
→ отказ: 429 `quota_exceeded` / 503 `admission_rejected` + `Retry-After` (оценка по drain rate).

Job (`check_job`):
1. Вход ready, размер ≤ per-family cap.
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
| ClamAV/ONLYOFFICE недоступен | health fail | деградация по политике (FILE_SECURITY/CONVERSION_ENGINE), alert |

Alerts → Notification Manager (admin) + WS system-канал + OTel метрики. Все пороги — settings (admin API).

## 10. Масштабирование профиля под другой сервер

Формула (предварительная, проверяется нагрузкой): `scale = RAM_host / 64 GB`; concurrency = max(1, floor(base × scale)); RAM задачи не уменьшается ниже минимума инструмента (office ≥ 3 GB, ocr ≥ 4 GB).

Пример **16 GB** (предложено, требует теста): office 1×3 GB (контейнер 3.5G), pdf 1×1.5 GB (2G), ocr 1×4 GB (4.5G, по умолчанию выключен настройкой), image 1×1 GB (1.5G), text 1×0.5 GB (1G), maintenance 1×0.5 GB; инфраструктура ≈ 5 GB; ОС резерв 2 GB. Пример **32 GB**: office 2×4, pdf 1×2, ocr 1×6, image 1×2, text 1×1.

Профиль переключается settings `resources.profile` (preset: `64gb`, `32gb`, `16gb`, `custom`); смена — admin API + аудит + событие; применяется Scheduler без перезапуска (контейнерные лимиты — через compose/перезапуск, документировано в UPDATE_MANAGEMENT.md).

## 11. Измерения и нагрузочная проверка (этап 21)

- Метрики на задачу: peak RSS (cgroup memory.peak), CPU time, длительность p50/p95, disk I/O, размер work.
- Сценарии locust (D-025): mixed load по семействам на профиле; отдельные пики office/ocr; большие файлы (1–2 GiB pdf); batch 100; длительная стабильность 2 ч.
- Критерии подтверждения профиля: нет OOM-kill при базовой concurrency; p95 длительности в пределах soft timeout; PSI в порогах; очередь дренируется; восстановление после пика без вмешательства.
- Результат: уточнённые значения в settings + отчёт в CHANGELOG/DECISIONS (изменение профиля — ADR).

## 12. Наблюдаемость ресурсов

- Sample каждые 5 с → `resource_samples` (raw 7 дней, hourly 90 дней).
- WS `system.resource_sample` (≤1/2 с) для живых графиков System Resources; REST history для диапазонов.
- OTel метрики: cpu, mem, disk, psi, queue_depth, effective_concurrency, admission_rejects, oom_kills, task_duration histograms.
- Страницы: System Overview (здоровье), System Resources (графики, лимиты, effective concurrency, admission-состояние, алерты) — FRONTEND.md §8–9.

## 13. Ключевые settings (иллюстративно)

```
resources.profile = "64gb"
resources.family.office = {concurrency:2, ram_per_task_gb:4, cpu_cores:2, timeout_soft:300, timeout_hard:600, max_input_mb:512}
resources.family.ocr    = {concurrency:1, ram_per_task_gb:6, cpu_cores:4, timeout_soft:1800, timeout_hard:3600, max_input_mb:1024}
resources.admission.disk_min_free_gb = 20
resources.admission.disk_min_free_pct = 10
resources.admission.queue_depth_cap = 500
resources.psi.cpu_some_threshold = 70
resources.psi.mem_full_threshold = 10
resources.isolation.mode = "auto"   # cgroup_delegated | rlimits_fallback
quota.user_bytes = null             # Personal Server: безлимит
```

Изменение — только admin API, с валидацией диапазонов, аудитом и событием. Значения по умолчанию синхронизированы с PROJECT.md §7.
