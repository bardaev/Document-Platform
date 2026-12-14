# RESOURCE_MANAGEMENT.md — Adaptive Resource Management

Версия: 2.0 (ЭТАП 0, ревизия Adaptive Resource Management, 2026-12-14, D-042; follow-up 2 — согласование cgroup memory.max/memory.current). Принцип Resource-aware.

**Модель:** динамическое адаптивное управление ресурсами. Document Platform не резервирует фиксированную долю RAM/CPU и не использует фиксированное число одновременных задач как обязательное. Платформа обнаруживает доступные ресурсы и фактическую нагрузку, рассчитывает безопасный динамический бюджет, использует свободную ёмкость когда сервер не занят, снижает интенсивность запуска новых задач при росте общей нагрузки и восстанавливает параллельность после нормализации. Приоритет — стабильность всей системы над скоростью конвертации.

**Независимость от конфигурации сервера:** 16/32/64 GB и любые другие конфигурации не требуют отдельных архитектурных профилей. Поведение определяется обнаружением ресурсов, динамическим бюджетом и режимом, а не пресетом RAM.

**Динамическое ≠ без ограничений.** Свободная ёмкость используется в пределах безопасного бюджета, задаваемого конфигурацией окружения, политикой защиты и системными ограничениями. Сохраняются жёсткие защитные ограничения для отдельных задач, Worker и всей платформы; OOM, критическое заполнение диска и неконтролируемое создание процессов не допускаются.

Исторический расчётный пример 64 GB / 8 ядер (D-040) сохранён в §10 как **тестовый ориентир, не обязательная конфигурация и не динамический бюджет**.

---

## 1. Трёхуровневая модель лимитов и уровни значений

Три уровня защитных ограничений сохранены (D-012/D-042):

```
Уровень 1: Хост / окружение — системные защитные ограничения и резервы (OS, parent cgroup, disk, PSI)
Уровень 2: Document Platform / Worker — защитный потолок платформы (ceiling) + потолки Worker; внутри — динамический бюджет
Уровень 3: Отдельная задача / sandbox плагина — защитные максимумы (per-job) + rlimits + дочерняя cgroup при делегировании
```

Различаемые уровни значений (не смешивать):

| Понятие | Смысл | Кто задаёт |
|---------|-------|------------|
| Системные защитные ограничения | жёсткие границы безопасности (OOM/disk/pids/timeout/per-job max) | архитектура + ОС, не отключаются режимом |
| Административные верхние пределы (ceiling) | максимум потребления платформы/Worker, который админ разрешает | admin settings |
| Динамический бюджет | безопасная ёмкость, доступная платформе **сейчас** с учётом нагрузки соседей | Resource Budget Manager (§16) |
| Оценка потребления задачи | прогноз RAM/CPU/IO/disk для запуска (история p95/peak, консервативный fallback) | Resource Monitor + статистика (§9/§15) |
| Фактическое потребление | измеряемое потребление Worker/задач/инфраструктуры | Resource Monitor (§15) |
| Текущая параллельность (effective concurrency) | сколько задач реально запускается сейчас | Dynamic Scheduler (§8) |

### 1.1 Три режима управления

Режимы меняют **поведение планировщика** (агрессивность, запасы, пороги), а не переключают фиксированные профили RAM.

| Режим | Поведение | Запас/пороги | Защитные лимиты |
|-------|-----------|--------------|-----------------|
| **adaptive (default)** | авто-обнаружение, динамический бюджет, использование свободных ресурсов, снижение при росте нагрузки соседей, авто-восстановление | сбалансированный резерв и headroom, стандартные PSI-пороги | все сохранены |
| **performance** | агрессивное использование доступной ёмкости, повышенная динамическая параллельность | меньший headroom, более поздняя реакция на давление | все сохранены; намеренный OOM запрещён; обход security запрещён |
| **conservative** | минимальное влияние на соседей, низкая агрессивность запуска | больший резерв/headroom, раннее снижение параллельности | все сохранены |

Переключение режима — admin settings + аудит + событие; применяется Scheduler/Budget Manager без перезапуска. Adaptive устанавливается по умолчанию.

## 2. Глобальные ограничения хоста/окружения (уровень 1)

| Ресурс | Защитное ограничение | Реакция |
|--------|----------------------|---------|
| RAM | системный резерв `host_memory_reserve` (pct + floor от memory_basis); бюджет = min(host/env/platform headroom) − прогноз роста активных задач (§3.1), без двойного вычета текущего потребления | mem PSI full > порога → пауза запуска тяжёлых задач; OOM-защита |
| CPU | потолок платформы `cpu_usage_ceiling`/cpu.max; cpu.weight для уступки соседям | cpu PSI some > порога → снижение интенсивности запуска |
| Disk (том хранилища) | `disk_free_reserve`: свободно ≥ max(floor, pct) для приёма; критический недостаток → block | block uploads/dispatch; emergency pause; безопасная очистка временных файлов |
| Disk I/O | io.weight/io.max где доступно; io PSI | снижение дисковой активности при давлении |
| Processes | pids.max платформы/Worker/задачи; контроль дочерних процессов | fork-bomb → kill задачи, permanent alert |
| Network | изоляция Worker сохранена; сетевые исключения контролируются; возможность ограничения активности | нарушение → kill + alert |
| Swap | буфер, не рабочая память; swap usage/активность monitored | высокая активность → предупреждение, снижение запуска |

Платформа **не изменяет** ограничения сторонних приложений/контейнеров/systemd/системные настройки без отдельного разрешения администратора (§17).

## 3. Семейства Worker: защитные максимумы и оценки (уровень 2)

Очереди/семейства сохранены: `office`, `pdf`, `ocr`, `image`, `text`, `maintenance`. Каждое семейство — отдельный Worker-контейнер с **защитным потолком** (не фиксированный бюджет). Число одновременных задач — **динамическое** (§8), не обязательная константа.

Защитные per-job максимумы (основаны на типе операции и безопасности; admin `per_job_limits` может ужесточить/ослабить в допустимых диапазонах) и справочные стартовые оценки parallelism:

| Семейство | per-job RAM max (защитный) | per-job CPU max | Timeout soft/hard (с) | Max вход (защитный) | Стартовая оценка concurrency (ориентир, не константа) |
|-----------|---------------------------:|----------------:|--------------------:|--------------------:|------------------------------------------------------:|
| office | 4 GB | 2 ядра | 300 / 600 | 512 MiB | 2 |
| pdf | 2 GB | 2 ядра | 120 / 300 | 2 GiB | 2 |
| ocr | 6 GB | 4 ядра | 1800 / 3600 | 1 GiB | 1 |
| image | 2 GB | 2 ядра | 60 / 120 | 256 MiB | 2 |
| text | 1 GB | 1 ядро | 120 / 240 | 64 MiB | 2 |
| maintenance | 512 MB | 0.5 | 3600 / 3900 | — | 2 |

- Защитные максимумы — жёсткие границы безопасности задачи (RLIMIT_AS/cgroup memory.max, cpu.max, NPROC, FSIZE, timeout). Динамическая модель **не позволяет** одной задаче бесконтрольно потреблять память сервера.
- Стартовые оценки concurrency — лишь начальный ориентир Scheduler; фактическая параллельность = min(бюджетная цель, per-worker потолок, admin cap) и регулируется динамически.
- Потолки Worker-контейнеров (memory.max/cpu.max/pids.max) задаются как защитные ceilings (§6), а не постоянное потребление. Overhead контейнера включает Worker-процесс, runner, буферы и пиковые вспомогательные процессы (veraPDF JRE `-Xmx512m` для office/pdf/ocr; restic `GOMEMLIMIT` для maintenance).
- Прогноз потребления запускаемых задач берётся из истории (§9: peak/p95 по семействам); при недостатке статистики — консервативная оценка (не ниже защитного минимума инструмента).

### 3.1 Динамический бюджет платформы (расчёт RAM)

Бюджет рассчитывает Resource Budget Manager (§16) periodically и при значимых изменениях нагрузки/лимитов. Алгоритм **разделяет** лимиты, текущее потребление и доступную память, **не вычитает повторно** фактическое потребление, уже учтённое в метриках, и **не смешивает scopes разных cgroup** (лимит и current всегда одной cgroup).

#### Величины (все в байтах, если не указано иное)

| # | Величина | Смысл | Источник |
|---|----------|-------|----------|
| 1 | `host_memory_total` (H_total) | физическая память хоста | MemTotal; внутри контейнера может быть неизвестна/недостоверна |
| 2 | `host_memory_available` (H_avail) | доступная память хоста по системным метрикам; **уже отражает текущее потребление всех процессов** (включая инфраструктуру/Worker платформы) и reclaimable-кэш; это оценка, а не лимит | MemAvailable либо консервативная оценка |
| 3 | `environment_memory_limit` (E_limit) | эффективный лимит окружения: min конечных `memory.max` по применимой цепи cgroup (корневая cgroup платформы + предки). Используется для `memory_basis` и диагностики; **в формуле headroom не используется как пара с единственным current** — env_headroom считается по каждой cgroup отдельно (алгоритм ниже). `max`/отсутствует на всех уровнях → неограничен (+∞) | cgroup memory.max цепи |
| 4 | `environment_memory_current` (E_current(c)) | фактическое потребление **каждой** cgroup c применимой цепи; всегда сопоставляется с `memory.max` **той же** cgroup. Current предка включает платформу, sibling-контейнеры и прочих вложенных потребителей | cgroup memory.current каждого уровня цепи |
| 5 | `platform_memory_limit` (P_limit) | административный потолок Document Platform (собственный scope платформы); `null` → auto (§13) | settings ceiling |
| 6 | `platform_memory_current` (P_current) | фактическое потребление платформы: `memory.current` корневой cgroup платформы (включает инфраструктуру + Worker + задачи); сопоставляется только с потолком, заданным для собственного scope платформы. Если корневая cgroup платформы входит в цепь окружения, её headroom уже учтён в env_headroom — повторного учёта нет. Без единой корневой cgroup (fallback без делегирования) — сумма memory.current платформенных cgroup | memory.current корневой cgroup платформы |
| 7 | `host_memory_reserve` (R) | системный резерв = max(floor_bytes, pct × memory_basis); memory_basis = H_total если известен, иначе E_limit если ограничен, иначе консервативный fallback | settings reserve |
| 8 | `neighbor_headroom` (N) | дополнительный запас под рост соседних приложений (режим-зависим); применяется на уровне хоста (соседи вне cgroup платформы) | режим + PSI/нагрузка соседей |
| 9 | `active_jobs_growth_estimate` (G) | прогноз **дополнительного** роста памяти уже работающих задач, ещё не отражённого в current = Σ max(0, predicted_peak_i − current_i); из истории p95/peak; при отсутствии статистики — консервативная оценка | resource_usage_stats + Monitor |
| 10 | `new_jobs_budget` (B) | безопасная ёмкость для **запуска новых** задач (сумма их прогнозов должна помещаться в B) | расчёт ниже |

#### Алгоритм

```
# Headroom каждого уровня — отдельное действующее ограничение.
# Текущее потребление УЖЕ учтено в соответствующем показателе (H_avail / memory.current_c / P_current).
host_headroom = H_avail − R − N              # только если H_avail достоверен; иначе консервативный fallback

# Цепь окружения: корневая cgroup платформы + все применимые предки.
# Для каждой cgroup c с конечным memory.max лимит и current берутся из ОДНОЙ И ТОЙ ЖЕ cgroup:
headroom_c    = max(0, memory.max_c − memory.current_c)
env_headroom  = min(headroom_c)              # по всем cgroup цепи с конечным лимитом;
                                             # уровни с memory.max = max/отсутствует не участвуют;
                                             # при недоступном memory.current_c headroom_c = 0
                                             # (консервативный fallback) + degraded_observability

platform_headroom = P_limit − P_current      # только если P_limit конечен; обе величины — собственного
                                             # scope платформы; null=auto разрешается по §13 до расчёта;
                                             # подстановка родительского лимита вместо P_limit запрещена

capacity = min(применимые конечные headroom) # наиболее строгий действующий уровень
B        = max(0, capacity − G)              # G вычитается ОДИН раз: будущий рост, не входящий в current
```

Admission/dispatch: сумма прогнозов потребления запускаемых задач ≤ B; каждый прогноз ≤ per-job protective max (§3/§4). B — ёмкость для новых задач, а не резервирование памяти.

#### Отсутствие двойного учёта и смешения scopes (инварианты)

- Инфраструктура и активные задачи **не вычитаются отдельно**: их потребление уже входит в `H_avail` (как часть общей загрузки хоста), в `memory.current` соответствующих cgroup и в `P_current`. Повторный вычет `infra_measured`/`active_measured` запрещён.
- Единственная дополнительная вычетка — `G` (прогноз ещё не наступившего роста работающих задач), поскольку current-метрики отражают только текущее потребление.
- **`memory.max` и `memory.current` всегда берутся из одной и той же cgroup.** Вычитать `memory.current` дочерней cgroup из `memory.max` родительской **запрещено**: при наличии sibling-контейнеров это завышает свободную память. Потребление siblings учитывается через `memory.current` общего предка.
- Если наиболее строгий лимит установлен у родителя, связывающим является headroom именно этого родителя (его max − его current), а не current дочерней cgroup.
- `H_avail` и `E_limit` **не сравниваются напрямую** как «доступное vs лимит»: это разные величины (оценка свободной памяти хоста vs жёсткая граница cgroup). Каждая образует собственный headroom; итог ограничивается наиболее строгим применимым уровнем.
- `platform_headroom` считается только в собственном scope платформы: административный потолок P_limit (или auto-потолок собственной cgroup платформы, §13) минус P_current той же платформенной cgroup. Смешивать родительский абсолютный лимит с current платформы запрещено.

#### Особые случаи

- **`memory.max = max` / ограничение отсутствует на уровне:** этот уровень не участвует в min env_headroom; действуют остальные уровни цепи, host/platform уровни и protective caps. Если неограничены все уровни, env term пропускается. Бюджет не становится неограниченным (остаются host_headroom, P_limit, protective caps, fallback).
- **Отсутствие `MemAvailable`:** H_avail оценивается консервативно (MemFree + reclaimable − запас) либо host_headroom заменяется консервативным fallback; никогда не принимать H_total за доступную память; `degraded_observability`.
- **Недоступность части cgroup-метрик:** недостающий term заменяется консервативным fallback (не +∞); бюджет **не увеличивается** из-за отсутствия данных; `degraded_observability`. Если `memory.current` недоступен у cgroup с конечным `memory.max`, подставлять current дочерней cgroup **запрещено**: headroom этого уровня принимается за 0 (консервативный worst-case), запуск новых задач гейтится до восстановления метрик; работающие задачи не останавливаются; событие + `degraded_observability`.
- **Контейнер/VM:** используются ограничения окружения, а не всего хоста; H_total может быть известен, но не считается доступным целиком; discovery flag `virtualized`. Если часть цепи предков вне наблюдаемого namespace (`cgroupns=private`), применяется наблюдаемая часть цепи; внешние лимиты не считаются отсутствующими — защиту обеспечивают host-метрики (H_avail отражает общую загрузку хоста) и консервативный fallback; `confidence`↓ / `degraded_observability`.
- **Родительские cgroup и siblings:** env_headroom = min headroom по всем уровням цепи с конечным лимитом, каждый уровень считается по собственным max/current; связывающим является уровень с наименьшим headroom (не обязательно с наименьшим лимитом). Если строжайший лимит у родителя — связывает headroom родителя (его current включает потребление sibling-контейнеров); если лимит ребёнка строже, связывающий уровень определяется min headroom (сценарии A/C). Сценарии B/C/E (§18).
- **Изменение потребления siblings:** `memory.current` предков обновляется Monitor каждый интервал; рост потребления siblings уменьшает headroom предка → env_headroom и запуск новых задач снижаются; при снижении бюджет восстанавливается с гистерезисом (`recovery_hysteresis`). Изменение лимитов/топологии предков — re-discovery (§14). Сценарий F (§18).
- **Платформа без единой корневой cgroup (fallback без делегирования):** P_current = сумма memory.current платформенных cgroup; применимая цепь — объединение цепей предков этих cgroup (общие предки учитываются один раз в min); административный P_limit применяется к суммарному потреблению платформы; правило парности max/current одного уровня сохраняется.
- **`memory.high` vs `memory.max`:** memory.max — жёсткая граница (OOM внутри cgroup, не всего хоста); memory.high — мягкий порог throttling/reclaim. capacity считается по max; приближение current к high → раннее снижение запуска новых задач (без принудительной остановки работающих).
- **Административный потолок `null`:** auto-поведение §13: P_limit = конечный memory.max **собственной** корневой cgroup платформы (в паре с P_current той же cgroup); если собственная cgroup платформы неограничена — platform term пропускается (ограничения предков уже учтены в env_headroom по их собственным max/current). Подставлять родительский абсолютный лимит как P_limit с вычетом только P_current запрещено. Ограниченность бюджета обеспечивают host-уровень или консервативный fallback cap. Бюджет никогда не ∞.
- **Отсутствие статистики потребления задач:** G и прогнозы новых задач консервативны (per-job protective max как верхняя оценка; G = Σ protective_max работающих × factor); бюджет не завышается.
- **Изменение лимитов/потребления во время работы:** re-discovery + пересчёт бюджета (включая изменение лимитов и current предков, рост/снижение sibling usage); гистерезис; новый более строгий лимит соблюдается немедленно; если current > новый лимит → пауза dispatch + alert (работающие завершаются либо protective OOM-изоляция).
- **Перезапуск Resource Budget Manager:** консервативный старт из persisted settings/samples (последний бюджет × safety factor), затем адаптация; dispatch gating сохранён; бюджет не завышается.

#### Защитное поведение при недостоверных метриках

Консервативный fallback; бюджет **не увеличивается** на основании недостоверных данных; флаг `degraded_observability`; защитные максимумы не нарушаются; причина ограничения отображается в UI (System Resources). Режимы (adaptive/performance/conservative) меняют R/N/G-factor/пороги, но не отменяют protective caps и не делают бюджет неограниченным.

#### Прочие ресурсы и пересчёт

- Аналогично по уровням рассчитываются CPU-бюджет (quota/weight + давление), I/O-бюджет (weight/max + io PSI), pids-бюджет; текущее потребление не вычитается повторно.
- Бюджет пересчитывается при изменении нагрузки/режима/состава активных задач/лимитов; история изменений сохраняется (§12) и публикуется событием `system.budget_changed`.

## 4. Лимиты отдельных задач (уровень 3, защитные)

| Измерение | Механизм | Значения |
|-----------|----------|----------|
| RAM | RLIMIT_AS + cgroup memory.max (при делегировании) | per-job max (§3); OOM-kill дочернего процесса → изоляция + transient retry + диагностика |
| CPU | RLIMIT_CPU + cgroup cpu.max | per-job cores; soft/hard timeout |
| Execution Time | soft → SIGTERM группы; hard → SIGKILL | §3 |
| Processes | RLIMIT_NPROC=64; cgroup pids.max=128 | fork-bomb защита; контроль завершения дочерних процессов после задачи |
| File Size (вход) | per-family max + глобальный upload cap 5 GiB | validation/admission |
| File Size (выход) | RLIMIT_FSIZE = min(вход × 4, 10 GiB) | превышение → resource error |
| Disk (work) | прогноз вход × disk_multiplier × 1.2 ≤ свободно; резерв под временные файлы | отказ/ожидание при нехватке |
| Network | sandbox none; исключения ONLYOFFICE internal / restic offsite-хост | нарушение → kill + permanent alert |
| Concurrency | effective_concurrency(family) от Dynamic Scheduler | §8 |
| PDF/A-валидация | veraPDF CLI `-Xmx512m`, RLIMIT_AS 768 MB | учтено в overhead Worker (§3/§6) |

Защитные per-job ограничения **не отменяются** динамической моделью и режимами.

## 5. Linux cgroups v2

- Хост: cgroups v2 unified — требование развёртывания. Обнаружение доступности и контроллеров — Resource Discovery (§14).
- **Иерархия платформы:** родительская cgroup платформы (например `document-platform.slice`) с защитным потолком (memory.max/cpu.max/io.max/pids.max = admin ceiling, ограниченный окружением). Worker-контейнеры и задачи — дочерние cgroup внутри неё.
- **Делегирование:** Worker-контейнеру передаётся делегированный subtree (`cgroupns=private`, `/sys/fs/cgroup` rw внутри namespace, `cgroup.subtree_control` +memory +cpu +io +pids). Resource Manager создаёт дочернюю cgroup задачи `task.slice/job-<id>` с per-job max; при наличии делегирования может динамически менять **собственные** дочерние cgroup (memory.high/max, cpu.max/weight, io.weight/max, pids.max) в пределах потолка.
- **memory.high** — мягкое ограничение (throttling/reclaim) для Worker/платформы где применимо; **memory.max** — жёсткая граница (OOM-kill внутри cgroup, не всего хоста).
- **cpu.weight** — уступка CPU соседям (платформа имеет пониженный weight по умолчанию); **cpu.max** — quota-потолок.
- **io.weight / io.max** — где доступно; снижение дисковой активности при io PSI.
- **pids.max** — защита от fork bomb на уровне платформы/Worker/задачи.
- Метрики: memory.current/peak/events (oom/oom_kill), cpu.stat, io.stat, pids.current, `/proc/pressure/{cpu,memory,io}` (PSI хоста и cgroup).
- **Fallback при недоступности механизмов:** если делегирование/контроллер недоступны — контейнерные потолки + rlimits + регулирование запуска (concurrency-gating); режим `isolation_mode: cgroup_delegated | rlimits_fallback` детектируется и отображается. Динамическое изменение cgroup не предполагается доступным везде; адаптация через concurrency работает всегда.
- Ядро ≥ 5.13 рекомендовано (PSI в cgroups, зрелый delegation).

## 6. Docker Compose: потолки, не бюджеты; динамическая реализуемость

- Docker Compose задаёт **защитные потолки** контейнеров (memory/cpus/pids) и родительскую границу платформы. Они **не трактуются** как обязательное постоянное потребление или фиксированный бюджет Worker.
- **Docker Compose сам по себе не распределяет ресурсы динамически** между Worker. Динамика обеспечивается: (а) регулированием запуска новых задач (Scheduler, основной механизм), (б) записью в **собственные** дочерние cgroup платформы при делегировании (memory.high/max, cpu.weight/max, io.weight/max) в пределах потолка.
- **Worker не имеет доступа к Docker socket.** Resource Manager (api/maintenance) управляет только cgroup, принадлежащими платформе; не изменяет Docker-конфигурацию других контейнеров.
- Техническая реализуемость динамического изменения лимитов: для дочерних cgroup, созданных платформой внутри делегированного subtree — да (запись в memory.max/cpu.max/io.max/pids.max). Для лимитов самого контейнера, заданных Docker, — изменение требует обновления контейнера (не runtime); поэтому runtime-адаптация опирается на дочерние cgroup + concurrency, а не на переконфигурацию Docker.
- **Варианты архитектуры, если раздельные Worker-контейнеры мешают динамическому распределению** (описаны, не внедрены без ADR):
  - **A (предпочтительный, сохраняет изоляцию):** раздельные контейнеры под общей родительской cgroup платформы с делегированием; per-worker memory.high/max и per-task cgroup регулируются Resource Manager. Изоляция семейств сохранена.
  - **B:** единый Worker-контейнер с per-task дочерними cgroup — упрощает общий бюджет, но ослабляет изоляцию семейств; требует отдельного ADR + согласования (не принимается молча).
  - **C (fallback всегда):** статические потолки + адаптация только через concurrency-gating; без runtime-resize cgroup. Работает в любом окружении.
- Modular Monolith и изоляция Worker не меняются без отдельного ADR и согласования пользователя (D-001/D-012/D-042).

Иллюстративные потолки (не бюджеты; пример для ориентира, реальные ceilings — admin/окружение):

```yaml
# фрагмент deploy/compose.yml — иллюстрация, не рабочий файл
services:
  worker-office:
    image: document-platform/worker:${VERSION}
    command: celery -A workers.celery_app worker -Q office --prefetch-multiplier=1   # -c регулируется динамически
    deploy:
      resources:
        limits: {memory: <ceiling>, cpus: "<ceiling>", pids: 512}   # защитный потолок, не фиксированный бюджет
    cgroup: private
    read_only: true
    security_opt: ["no-new-privileges:true"]
    cap_drop: ["ALL"]
    networks: [internal]
    # без Docker socket; родительская cgroup платформы задаёт общий потолок
```

## 7. Admission Control

Проверки **при приёме** (API) и **перед запуском** (Scheduler/Worker):

Upload (`check_upload`): аутентификация/квота; declared_size ≤ cap; disk free ≥ `disk_free_reserve` + запас; активные загрузки < cap; **ClamAV required: недоступность clamd → 503 (fail-closed)**. Отказ → 429/503 + Retry-After.

Job (`check_job` при создании): валидация входа/пары/профиля; protective per-job caps; оценка потребления. **При нехватке ресурсов задача НЕ отклоняется, а остаётся в очереди (`queued`)** — запуск gating-ится Scheduler. 503 только для disk-critical / clamav-down / maintenance-mode.

Dispatch (`check_dispatch` перед стартом): доступность ресурсов в динамическом бюджете; текущая нагрузка/PSI соседей; прогноз потребления задачи; ограничения семейства и per-job; disk; pids; возможность безопасного выполнения. Если ресурсов недостаточно — задача остаётся queued, запуск не производится с нарушением защитных ограничений. Повторная проверка в Worker перед стартом (двойной контроль).

Решения логируются; причины отказа/ожидания доступны в API/UI (§12, FRONTEND System Resources).

## 8. Dynamic Resource Scheduler

Цикл (`resource_monitor_interval`, default 5 с; решение о запуске — чаще):

1. Прочитать Discovery/Monitor/Budget (§14–16): доступные ресурсы, нагрузка хоста и соседей, PSI, динамический бюджет, фактическое потребление, история.
2. Вычислить `effective_concurrency(family)` = min(бюджетная цель семейства, per-worker protective cap, admin `per_worker_limits.concurrency_cap`, стартовая оценка как верхний ориентир). Цель растёт при свободной ёмкости и падает при давлении.
3. Выбрать момент запуска и подходящий Worker: из `queued`/наступивших `retrying` по `priority DESC, created_at` + **aging против голодания** низкоприоритетных задач; чередование пользователей/семейств.
4. **Основной механизм адаптации — регулирование запуска новых задач.** Уже работающая задача не всегда может безопасно уменьшить RAM; поэтому Scheduler не приостанавливает и не завершает работающие конвертации при обычном росте нагрузки (только protective limits/OOM/timeout/cancel).
5. Учёт разных требований OCR/Office/PDF/Image/Text (прогнозы и protective caps per family).
6. Увеличение параллельности после нормализации нагрузки (гистерезис `recovery_hysteresis`); уменьшение при признаках перегрузки (PSI/бюджет/соседи).
7. Режимы (§1.1) меняют агрессивность/headroom/пороги, не фиксированные профили.
8. `manual_pause_dispatch` — ручная пауза выдачи новых задач; восстановление автоматического режима — явной командой.
9. Изменения effective concurrency/бюджета персистятся и публикуются (`system.resource_alert`, `system.budget_changed`); UI показывает причину ограничения запуска.

Scheduler не меняет статусы задач (только Job Manager). Гейт на dispatch + повторный admission в Worker = двойная защита.

## 9. Обнаружение перегрузок и статистика

Сигналы и реакции (пороги — settings, режим-зависимы):

| Сигнал | Реакция |
|--------|---------|
| PSI cpu some/full > порога | снижение интенсивности запуска; performance — позже, conservative — раньше |
| PSI memory full > порога | пауза запуска тяжёлых задач (ocr/office); защита от OOM |
| PSI io some/full > порога | снижение дисковой активности, io.weight |
| cgroup memory.events oom_kill > 0 | изоляция задачи, transient retry, диагностика; при повторе — снижение цели семейства |
| Disk free < reserve / critical | block uploads/dispatch; emergency pause; безопасная очистка временных файлов |
| Queue depth > cap | новые задачи queued; alert; anti-starvation aging |
| Dispatch latency p95 > порога | alert (очередь не дренируется) |
| Lease expirations > порога | alert critical, Recovery sweep |
| Swap usage/активность > порога | предупреждение, снижение запуска |
| Нагрузка сторонних приложений растёт | уменьшение headroom → снижение запуска (good neighbor) |
| ClamAV недоступен (required) | fail-closed (D-017) |
| Offsite lag/fail | alert critical, локальные наборы целы (D-041) |
| Метрики недоступны/недостоверны | консервативный fallback + degraded_observability flag |

Статистика и прогнозирование (сохраняя существующие метрики): история пикового потребления по семействам; среднее и p95 RAM; CPU time; disk I/O; длительность задач; причины отказа Admission; история concurrency; история динамического бюджета; количество OOM и нарушений лимитов. Накопленные данные уточняют оценки будущих задач. **Прогноз не отменяет защитные ограничения**; при недостатке статистики — консервативная оценка.

## 10. Независимость от конфигурации сервера; исторические ориентиры

Архитектура не зависит от конкретной конфигурации: Discovery определяет ресурсы окружения, Budget Manager рассчитывает бюджет, Scheduler регулирует параллельность. Отдельные профили под 16/32/64 GB **не разрабатываются**.

**Исторический расчётный пример (D-040, тестовый ориентир — НЕ обязательная конфигурация и НЕ динамический бюджет):** хост 64 GB / 8 ядер; справочные per-job 4/2/6/2/1 GB и стартовые concurrency 2/2/1/2/2; пример статического бюджета: worker-контейнеры ≈ 30.5 GB (с overhead veraPDF/restic), инфраструктура ≈ 8 GB, ClamAV 2 GB, резерв ОС ≥ 8 GB ⇒ ≈ 48.5 GB зарезервировано, запас ≈ 15.5 GB; полный режим с ONLYOFFICE/otel ≈ 53 GB. Эти числа иллюстрируют расчёт на конкретном хосте и используются как ориентиры нагрузочных тестов; в adaptive-модели бюджет вычисляется динамически и не равен этим константам. Примеры 16/32 GB — аналогичные исторические ориентиры, не пресеты.

ClamAV (2 GB) и резерв ОС учитываются в динамическом бюджете как инфраструктура/резерв; на малых хостах при нехватке памяти ClamAV required может быть заменён режимом on (fail-closed processing) с явным ADR/подтверждением, но не off в production.

## 11. Измерения и нагрузочная проверка (этап 21)

- Метрики на задачу: peak RSS (memory.peak), p95 RAM, CPU time, длительность p50/p95, disk I/O, размер work; отдельно peak veraPDF/restic.
- Проверка **динамического распределения** под различной нагрузкой (сценарии §18): простой → минимум потребления; одна задача → запуск; много задач → рост параллельности в пределах бюджета; сторонняя нагрузка → снижение запуска; исчезновение нагрузки → восстановление; CPU/memory/io pressure → реакции; disk critical → block; OOM задачи → изоляция; потолок платформы → очередь; перезапуск Resource Manager → безопасное состояние; недоступность PSI → fallback; разные RAM/CPU; работа внутри ограниченного контейнера; неизменность ограничений сторонних сервисов; корректность cgroup-headroom (сценарии A–H: парность max/current одной cgroup, min по цепи предков, siblings, fallback при недоступном current, неограниченные уровни, platform ceiling null/admin).
- Критерии: 0 OOM хоста/платформы при защитных лимитах; per-job OOM изолирован; бюджет сходится с фактическим потреблением; соседние приложения не деградируют при изоляции на уровне ОС; восстановление после пика без вмешательства; защитные лимиты не нарушены ни в одном режиме.
- Результат: уточнённые protective caps/оценки/пороги в settings + отчёт; изменение защитных максимумов — ADR. Исторический профиль 64 GB не «подтверждается как конфигурация», а используется как тестовый ориентир.

## 12. Наблюдаемость ресурсов

- Sample каждые `resource_monitor_interval` (default 5 с) → `resource_samples` (raw 7 дней, hourly 90 дней); расширенный payload: discovered/available/budget/actual/ceilings/mode/pressure/reason.
- **История динамического бюджета** → `resource_budget_history` (ts, mode, budget, reason, confidence); retention 90 дней.
- **Статистика потребления по семействам** → `resource_usage_stats` (peak/p95 RAM, cpu_time, io, duration_p95, oom_count, admission_reject_reasons); окно агрегации.
- WS `system.resource_sample` (≤1/2 с) и `system.budget_changed` для живых графиков/истории; REST history для диапазонов.
- OTel метрики: cpu, mem, disk, psi, queue_depth, effective_concurrency, dynamic_budget, admission_rejects/waits, oom_kills, task_duration histograms.
- Страницы: System Overview (здоровье), System Resources (обнаруженные/доступные/бюджет/фактические/потолки, нагрузка хоста, pressure, режим, история бюджета, причина ограничения, ручная пауза) — FRONTEND.md §3.8–3.9.
- **Честность метрик:** если ОС/окружение не предоставляет метрики, UI показывает `degraded_observability` и не создаёт ложного впечатления точного знания свободных ресурсов.

## 13. Настройки администратора (согласованы с существующей системой settings)

Концептуальный перечень задания сопоставлен с существующими ключами (без дублирования). Единицы/диапазоны/безопасные default:

| Концептуальный параметр | Ключ settings | Default (безопасный, адаптивный) | Единицы/диапазон |
|-------------------------|---------------|----------------------------------|------------------|
| resource_management_mode | `resources.mode` | `adaptive` | enum adaptive/performance/conservative |
| platform_resource_ceiling | `resources.ceiling.{memory_bytes,cpu_quota,io_weight,pids}` | `null` = авто из окружения | bytes/quota/weight/count; ≥0 |
| host_memory_reserve | `resources.reserve.memory.{pct,floor_bytes}` | pct 10, floor 1 GiB | pct 0–50; bytes ≥0 |
| cpu_usage_ceiling | `resources.ceiling.cpu_pct` | null = авто | pct 0–100 |
| memory_usage_ceiling | `resources.ceiling.memory_pct` | null = авто | pct 0–100 |
| disk_free_reserve | `resources.admission.disk_min_free_gb` / `disk_min_free_pct` | 20 GiB / 10% | GiB ≥0; pct 0–50 |
| io_pressure_thresholds | `resources.pressure.io.{some,full}` | some 20, full 10 | % avg10 |
| cpu_pressure_thresholds | `resources.pressure.cpu.{some,full}` | some 70, full 50 | % avg10 |
| memory_pressure_thresholds | `resources.pressure.memory.{some,full}` | some 10, full 5 | % avg10 |
| per_job_limits | `resources.per_job.<family>.{ram_max_bytes,cpu_cores,timeout_soft,timeout_hard,max_input_bytes,nproc,fsize}` | защитные максимумы §3 | bytes/cores/s/count |
| per_worker_limits | `resources.per_worker.<family>.{memory_max_bytes,cpu_quota,pids,concurrency_cap}` | ceilings §6; concurrency_cap null=авто | bytes/quota/count |
| dynamic_concurrency_enabled | `resources.dynamic_concurrency` | true | bool |
| resource_monitor_interval | `resources.monitor_interval_s` | 5 | s 1–60 |
| recovery_hysteresis | `resources.recovery_hysteresis_s` | 300 | s 0–3600 |
| manual_pause_dispatch | `resources.manual_pause` | false | bool |
| conservative fallback | `resources.fallback.min_budget_bytes` | безопасный минимум (напр. 512 MiB) | bytes ≥0 |

Сохранённые существующие ключи: `resources.admission.queue_depth_cap` (500), `resources.isolation.mode` (auto), `security.clamav.mode` (required), `security.verapdf.enabled` (true), `quota.user_bytes`.

**Устарели (заменены adaptive-моделью, не используются как обязательные):** `resources.profile` (пресеты 64gb/32gb/16gb), фиксированные `resources.family.*.concurrency` как константы, `resources.optional_pressure`. Исторические значения сохранены в §10 как ориентиры. Значения по умолчанию **не предполагают 64 GB**; все RAM-зависимые default выражены как pct/floor/auto.

Изменение — admin API + валидация диапазонов + аудит + событие. Protective per-job максимумы нельзя ослабить ниже безопасного минимума инструмента без ADR.

#### Поведение `null = auto` (конкретное; операции с null в формуле запрещены)

Каждое null разрешается в конечное значение либо в явное правило «term не применяется» **до** вычисления бюджета (§3.1):

- `resources.ceiling.memory_bytes = null` → auto: P_limit = конечный `memory.max` **собственной** корневой cgroup платформы (в паре с P_current той же cgroup). Если собственная cgroup платформы неограничена — platform level не добавляет отдельный headroom term (term пропускается): все конечные лимиты предков уже учтены в env_headroom по каждой cgroup отдельно, включая siblings. **Подставлять родительский абсолютный лимит как P_limit с вычетом только P_current запрещено** — это смешение scopes, завышающее headroom при наличии siblings. Ограниченность бюджета: host_headroom если H_avail достоверен; иначе консервативный fallback cap (`resources.fallback.min_budget_bytes`) + `degraded_observability`. Никогда не ∞.
- `resources.ceiling.memory_pct = null` → процентный потолок не применяется; если задан — P_limit = min(bytes_or_auto, pct × memory_basis); результирующий потолок применяется к собственному scope платформы и сопоставляется с P_current той же cgroup. `memory_basis` = H_total если известен, иначе E_limit если ограничен, иначе консервативная оценка.
- `resources.ceiling.cpu_quota = null` → quota = environment cpu.max если ограничен; иначе available_cores × period (с пониженным cpu.weight для уступки соседям); при недоступности метрик — консервативный fallback (напр. 1 ядро) + degraded.
- `resources.ceiling.cpu_pct = null` → дополнительный процентный потолок не применяется (уступка через cpu.weight + pressure-gating); если задан — quota ≤ pct × available_cores.
- `resources.ceiling.io_weight = null` → io.weight = пониженный default платформы (уступка соседям); io.max = environment io.max если ограничен.
- `resources.ceiling.pids = null` → pids.max = environment pids.max если ограничен; иначе безопасный default (напр. 512 для платформы).
- `resources.per_worker.<family>.concurrency_cap = null` → верхний ориентир = стартовая оценка §3; фактическая параллельность динамическая (§8).
- `resources.per_worker.<family>.memory_max_bytes/cpu_quota = null` → защитный ceiling = лимит собственного контейнера/родительской cgroup если ограничен; иначе консервативный fallback от discovery. Это protective cap Worker, а не отдельный headroom term бюджета: ограничения окружения уже учтены в env_headroom (§3.1), повторного учёта нет.
- Недостоверные/недоступные метрики при auto → консервативный fallback, бюджет не увеличивается, `degraded_observability`, причина в UI.

**Scope `platform_headroom`:** если P_limit задан администратором (или разрешён из собственной cgroup платформы), platform_headroom = P_limit − P_current, где P_current — memory.current корневой cgroup платформы, того же scope, для которого задан потолок. Если лимит окружения находится у родителя и родитель содержит sibling-контейнеры, ограничение родителя обеспечивается через env_headroom (max родителя − current родителя), а не через platform_headroom. Если административный P_limit шире эффективного ограничения окружения, capacity ограничивается env_headroom через min — текущее потребление не вычитается повторно.

## 14. Resource Discovery

Определяет (с учётом окружения, не только физического хоста):
- количество CPU и доступные CPU (nproc, affinity, cpuset);
- физическую и доступную RAM (MemTotal/MemAvailable);
- ограничения cgroups: для каждого уровня применимой цепи (корневая cgroup платформы + предки) — парные `memory.max`/`memory.current` **одной и той же** cgroup, cpu.max, cpuset; headroom каждого уровня с конечным лимитом (потребление siblings учитывается через current предка);
- файловые системы и свободное место (statvfs);
- доступность cgroups v2 и контроллеров (cpu/memory/io/pids);
- возможности контроля CPU/RAM/I/O/processes;
- текущие ограничения Docker и systemd **собственного окружения платформы** (read-only);
- наличие swap.

**Если платформа внутри контейнера/VM — не считать все ресурсы физического хоста доступными:** используются ограничения окружения (применимая цепь cgroup, строжайший memory.max/cpu.max), а не хостовые totals. Результат Discovery — величины для §3.1: `host_memory_total`, `host_memory_available`, применимая цепь cgroup с парными `memory.max`/`memory.current` каждого уровня (одна и та же cgroup), производный `environment_memory_limit` (min конечных лимитов; `max`/отсутствует на всех уровнях → unbounded), `platform_memory_limit` (admin/auto), `platform_memory_current` (корневая cgroup платформы), доступные CPU/ядра, файловые системы/свободное место, возможности контроллеров (cpu/memory/io/pids), swap, флаги `virtualized`/`degraded_observability`/`confidence`. Топология цепи и лимиты кэшируются и переобнаруживаются при изменении окружения/лимитов; `memory.current` каждого уровня (включая предков с siblings) обновляется Monitor каждый интервал — рост потребления siblings сразу уменьшает env_headroom. Недоступные метрики → confidence↓ + консервативный fallback (бюджет не увеличивается; current ребёнка не подставляется вместо current родителя).

## 15. Resource Monitor

Постоянно собирает (`resource_monitor_interval`): общую загрузку CPU; загрузку CPU платформы (cgroup cpu.stat); доступную RAM; memory/CPU/I/O pressure (PSI some/full avg10/60); swap usage и активность; свободное место; disk I/O (io.stat); количество процессов (pids.current); активные задачи; очередь; потребление Worker и отдельных задач (memory.current/peak, cpu.stat); `memory.current` каждого уровня применимой цепи cgroup, включая предков (рост потребления siblings виден через current предка и сразу уменьшает env_headroom, §3.1). Использует PSI, cgroups v2 и системные метрики где доступно.

Fallback: при недоступности PSI/части метрик — консервативные оценки, флаг `degraded_observability`, событие; UI честно отражает неполноту. Мониторинг **не является гарантией** защиты соседей (§17).

## 16. Resource Budget Manager

Рассчитывает динамический безопасный бюджет по алгоритму §3.1: раздельные host/env/platform headroom; env_headroom = min headroom по уровням применимой цепи cgroup с конечным лимитом, где headroom каждого уровня считается по `memory.max` и `memory.current` **одной и той же** cgroup (потребление siblings учитывается через current предка; смешивать лимит родителя с current ребёнка запрещено); capacity = min применимых конечных уровней; вычет только прогноза ещё не наступившего роста активных задач (G). Учитывает: физические и доступные ресурсы; ограничения родительских cgroup и их текущее потребление (поуровнево, re-discovery при изменениях); текущую нагрузку ОС и сторонних приложений; системный резерв; прогнозируемое потребление запускаемых задач; выбранный режим; административные ограничения (null разрешается в конечное значение либо явное «term не применяется» до расчёта, §13; родительский абсолютный лимит не подставляется как platform ceiling). **Фактическое потребление инфраструктуры и активных задач повторно не вычитается** — оно уже учтено в MemAvailable / memory.current соответствующей cgroup.

Не считает всё свободное пространство RAM гарантированно доступным для немедленного использования. Публикует `DynamicBudget{mem,cpu,io,pids,per_family_targets,reason,confidence,ts}`, историю (§12) и событие `system.budget_changed`. При перезапуске — консервативный старт из persisted settings/samples (последний бюджет × safety factor), затем адаптация; dispatch gating сохранён; бюджет не завышается. При недостоверных/недоступных метриках — консервативный fallback, `degraded_observability`, бюджет не увеличивается, protective maxima не нарушаются, причина ограничения в UI.

## 17. Защита других приложений («хороший сосед») и её границы

Механизмы уступки/ограничения платформы:
- **CPU:** cpu.weight (пониженный weight платформы для уступки), cpu.max ceiling, динамическое снижение запуска, обнаружение CPU pressure, admin верхний предел.
- **RAM:** memory.current/peak/events; memory.high (мягкое) где применимо; memory.max (жёсткое); системный резерв; контроль memory pressure; раннее прекращение выдачи тяжёлых задач; OOM-защита.
- **Disk I/O:** io PSI; io.weight/io.max где доступно; снижение активности при давлении; защита от заполнения.
- **Disk Space:** динамический контроль свободного места; резерв под временные файлы; block загрузок/задач при критическом недостатке; безопасная очистка временных файлов по правилам.
- **Processes:** pids.max; контроль дочерних процессов; fork-bomb защита; контроль завершения дочерних процессов после задачи.
- **Network:** изоляция Worker сохранена; контроль исключений; возможность ограничения активности.

**Запреты (без отдельного разрешения администратора):** изменять cgroups других приложений; изменять systemd-настройки сторонних сервисов; завершать чужие процессы; менять Docker-конфигурацию других контейнеров; изменять системные настройки.

**Явная граница гарантии:** гарантированная защита других приложений возможна **только при корректном разделении ресурсов на уровне ОС** (cgroups/systemd/Docker-лимиты самих сторонних сервисов, заданные администратором). PSI и мониторинг позволяют реагировать на общую нагрузку, но **сами по себе не гарантируют приоритет** другим приложениям. Если другие сервисы не изолированы и не имеют собственных ограничений, Document Platform **не может гарантировать** им абсолютную неприкосновенность ресурсов. Это отражается в документации и диагностике (`neighbor_isolation: unverified` warning на System Resources; рекомендация админу изолировать соседей на уровне ОС).

## 18. Обязательные тестовые сценарии (будущая реализация, этапы 20–21)

1. Сервер простаивает — платформа потребляет минимум ресурсов.
2. Поступает одна задача — запускается при наличии ресурсов.
3. Поступает много задач — параллельность растёт в пределах безопасного бюджета.
4. Запускается стороннее ресурсоёмкое приложение — платформа снижает интенсивность запуска новых задач.
5. Сторонняя нагрузка исчезает — параллельность постепенно восстанавливается (гистерезис).
6. Высокая CPU pressure — снижение нагрузки.
7. Высокая memory pressure — остановка запуска тяжёлых задач.
8. Недостаточно места на диске — безопасная блокировка загрузок и задач.
9. OOM отдельной задачи — изоляция и корректная диагностика.
10. Достижение верхнего лимита платформы — новые задачи остаются в очереди.
11. Перезапуск Resource Manager — восстановление безопасного состояния.
12. Недоступность PSI или части метрик — безопасный fallback.
13. Работа на серверах с разной RAM и количеством CPU.
14. Работа внутри контейнера с ограниченными ресурсами.
15. Проверка, что платформа не изменяет ограничения сторонних сервисов.

**Сценарии корректности cgroup-headroom (A–H; проверка парности scopes §3.1, follow-up 2):**

16. **Сценарий A — родительская cgroup с соседями:** parent `memory.max = 16 GiB`, `memory.current = 12 GiB` (включает siblings); дочерняя cgroup Document Platform `memory.max = 12 GiB`, `memory.current = 4 GiB`. Parent headroom = 4 GiB, child headroom = 8 GiB; итоговый env_headroom = **4 GiB**, а не 8 GiB и не 16 − 4 = 12 GiB.
17. **Сценарий B — лимит родителя строже лимита ребёнка:** parent max = 8 GiB / current = 6 GiB (headroom 2 GiB); child max = 12 GiB / current = 4 GiB (headroom 8 GiB). Выбирается parent headroom, рассчитанный по **parent current** (2 GiB), а не 8 − 4.
18. **Сценарий C — лимит ребёнка строже лимита родителя:** parent max = 16 GiB / current = 6 GiB (headroom 10 GiB); child max = 8 GiB / current = 4 GiB (headroom 4 GiB). Выбирается child headroom, рассчитанный по **child current** (4 GiB).
19. **Сценарий D — отсутствует parent memory.current:** parent max = 16 GiB, current недоступен; child max = 12 GiB / current = 4 GiB. Подставлять child current вместо parent current запрещено; parent headroom = 0 (консервативный fallback), env_headroom = 0, запуск новых задач гейтится, `degraded_observability`; бюджет не увеличивается; после восстановления метрик — пересчёт.
20. **Сценарий E — несколько уровней предков:** grandparent max = 32 GiB / current = 20 GiB (headroom 12 GiB); parent max = 16 GiB / current = 12 GiB (headroom 4 GiB); child max = 12 GiB / current = 4 GiB (headroom 8 GiB). env_headroom = min(12, 4, 8) = **4 GiB**; каждый уровень использует собственный current.
21. **Сценарий F — изменение sibling usage:** условия сценария A; рост sibling (parent current 12 → 15 GiB) уменьшает parent headroom до 1 GiB → запуск новых задач платформы ограничивается; снижение sibling usage (parent current 15 → 10 GiB) восстанавливает бюджет с учётом гистерезиса (`recovery_hysteresis`), не мгновенно.
22. **Сценарий G — cgroup без memory.max:** parent `memory.max = max` (неограничен), current = 12 GiB; child max = 12 GiB / current = 4 GiB. Неограниченный уровень исключается из min; env_headroom = 8 GiB; остальные защитные ограничения (host/platform/per-job) сохраняются; бюджет не становится неограниченным.
23. **Сценарий H — platform ceiling и null=auto:** условия сценария A (parent max 16 / current 12 GiB, siblings; child max 12 / current 4 GiB). (а) `resources.ceiling.memory_bytes = null`, собственная cgroup платформы неограничена: platform term пропускается, capacity ограничена parent headroom 4 GiB (и host-уровнем); величина 16 − 4 не вычисляется. (б) Административный P_limit = 10 GiB, P_current = 4 GiB: platform_headroom = 6 GiB; capacity = min(4, 6, host_headroom) = 4 GiB. (в) `null`, собственная cgroup платформы max = 10 GiB / current = 4 GiB: P_limit = 10 GiB в паре с P_current той же cgroup, platform_headroom = 6 GiB, capacity = min(4, 6, host_headroom) = 4 GiB; смешения scopes нет.

Сценарии 16–23 (A–H) обязательны: unit — табличный расчёт бюджета с синтетическими cgroup-метриками; integration/load — динамика siblings и fallback (TESTING.md §9.1).

Дополнительно: режимы adaptive/performance/conservative меняют поведение без нарушения защитных лимитов; manual_pause/resume; anti-starvation; прогноз не отменяет protective caps.
