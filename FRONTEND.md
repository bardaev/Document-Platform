# FRONTEND.md — Веб-интерфейс Material Design 3

Версия: 1.0 (ЭТАП 0). Принцип Material Design: интерфейс реализуется в стиле **Material Design 3** на базе MUI с кастомной MD3-темой (разрешение противоречия MUI=MD2 — D-008). Реализация — этап 18; данный документ — полная спецификация дизайн-системы и страниц.

Стек: React 18+, TypeScript 5 (strict), Vite, MUI v7, @material/material-color-utilities (тональные палитры), MUI Icons Rounded, TanStack Query v5, Zustand v5, react-router v7, react-hook-form + zod, tus-js-client, openapi-fetch (типизированный клиент из OpenAPI). Обоснования дополнений — DECISIONS.md D-009.

---

## 1. Дизайн-система

### 1.1 Общий подход

- Единый источник токенов: `src/shared/theme/tokens.ts` (цвета, типографика, отступы, форма, elevation, motion). MUI-тема собирается из MD3-ролей; компоненты используют только токены/роль-пропсы, хардкод цветов запрещён.
- Тональные палитры генерируются `@material/material-color-utilities` из seed-цвета (primary seed `#3D5AFE`, secondary/tertiary — производные). Значения ниже — зафиксированный baseline; генерация должна воспроизводить их (допуск ±1 тон).
- Светлая и тёмная темы — равноправны; переключение: light / dark / system (prefers-color-scheme); выбор хранится в Zustand + localStorage (не серверные данные).
- Плотность: comfortable (default) и compact (настройка Appearance) — влияет на высоты строк/полей.

### 1.2 Цветовые токены (MD3 roles)

| Роль | Light | Dark |
|------|-------|------|
| primary | #3F5AA9 | #B4C5FF |
| on-primary | #FFFFFF | #0A2E6E |
| primary-container | #DCE1FF | #26418F |
| on-primary-container | #00174B | #DCE1FF |
| secondary | #5A5D72 | #C3C5DD |
| on-secondary | #FFFFFF | #2C2F42 |
| secondary-container | #DFE1F9 | #434659 |
| on-secondary-container | #171A2C | #DFE1F9 |
| tertiary | #76546E | #E5BAD8 |
| on-tertiary | #FFFFFF | #44273E |
| tertiary-container | #FFD7F1 | #5C3D56 |
| on-tertiary-container | #2C1229 | #FFD7F1 |
| error | #BA1A1A | #FFB4AB |
| on-error | #FFFFFF | #690005 |
| error-container | #FFDAD6 | #93000A |
| on-error-container | #410002 | #FFDAD6 |
| surface | #FAF8FF | #121318 |
| on-surface | #1A1B21 | #E3E1E9 |
| on-surface-variant | #45464F | #C6C5D0 |
| surface-container-lowest | #FFFFFF | #0D0E13 |
| surface-container-low | #F4F3FA | #1A1B21 |
| surface-container | #EFEDF4 | #1E1F25 |
| surface-container-high | #E9E7EF | #292A30 |
| surface-container-highest | #E3E1E9 | #33343A |
| outline | #767680 | #90909A |
| outline-variant | #C6C5D0 | #45464F |
| inverse-surface | #2F3036 | #E3E1E9 |
| inverse-on-surface | #F2F0F7 | #2F3036 |
| inverse-primary | #B4C5FF | #3F5AA9 |
| scrim / shadow | #000000 | #000000 |

Семантические расширения (в MD3 нет success/warning — вводятся явно, D-008):

| Роль | Light | Dark |
|------|-------|------|
| success | #146C2E | #7EDC91 |
| on-success | #FFFFFF | #003913 |
| success-container | #C4F0C9 | #0F5223 |
| on-success-container | #00210A | #C4F0C9 |
| warning | #8A5A00 | #F5BE48 |
| on-warning | #FFFFFF | #4A2E00 |
| warning-container | #FFE0A6 | #6A4400 |
| on-warning-container | #2B1B00 | #FFE0A6 |

Маппинг статусов задач на чипы:

| Статус | Токен чипа | Иконка |
|--------|------------|--------|
| queued | surface-container-high / on-surface-variant | ScheduleRounded |
| validating | primary-container / on-primary-container | FactCheckRounded |
| processing | primary-container / on-primary-container + прогресс | AutorenewRounded |
| succeeded | success-container / on-success-container | CheckCircleRounded |
| failed | error-container / on-error-container | ErrorRounded |
| cancel_requested | warning-container / on-warning-container | CancelRounded |
| cancelled | surface-container-high / on-surface-variant (outline) | BlockRounded |
| retrying | warning-container / on-warning-container | ReplayRounded |

### 1.3 Типографика (MD3 type scale, шрифт Roboto self-hosted)

| Роль | Size/Line height | Weight | Letter spacing | Применение |
|------|------------------|--------|----------------|------------|
| display-large | 57/64 | 400 | -0.25 | редкие hero-блоки |
| display-medium | 45/52 | 400 | 0 | — |
| display-small | 36/44 | 400 | 0 | крупные метрики Dashboard |
| headline-large | 32/40 | 400 | 0 | заголовки страниц (desktop) |
| headline-medium | 28/36 | 400 | 0 | заголовки страниц (mobile) |
| headline-small | 24/32 | 400 | 0 | заголовки секций/диалогов |
| title-large | 22/28 | 400 | 0 | Top App Bar title |
| title-medium | 16/24 | 500 | 0.15 | заголовки карточек |
| title-small | 14/20 | 500 | 0.1 | подзаголовки, плотные списки |
| body-large | 16/24 | 400 | 0.5 | основной текст |
| body-medium | 14/20 | 400 | 0.25 | текст по умолчанию UI |
| body-small | 12/16 | 400 | 0.4 | подписи, helper text |
| label-large | 14/20 | 500 | 0.1 | кнопки, пункты меню |
| label-medium | 12/16 | 500 | 0.5 | чипы, badges |
| label-small | 11/16 | 500 | 0.5 | мелкие метки |

Числовые данные — tabular-nums. Длинные имена файлов — ellipsis + tooltip.

### 1.4 Система отступов

Базовая сетка **4 dp**. Токены: space-1=4, 2=8, 3=12, 4=16, 5=20, 6=24, 8=32, 10=40, 12=48, 16=64.

- Поля страницы: 16 (xs/sm), 24 (md+).
- Отступ между секциями: 24; между карточками: 16.
- Padding карточки: 16; диалога: 24; ячейки таблицы: 16 (dense 8).
- Вертикальный ритм форм: 16 между полями, 24 между группами.
- Touch-таргеты ≥ 48×48 dp.

### 1.5 Скругления и поверхности (shape + elevation)

Shape scale: none=0, extra-small=4, small=8, medium=12, large=16, extra-large=28, full=9999.

| Элемент | Shape | Поверхность/elevation |
|---------|-------|------------------------|
| Buttons (filled/text) | full | primary / transparent |
| FAB | large (16) | primary-container, level3 |
| Cards | medium (12) | elevated level1 / filled surface-container-highest / outlined |
| Dialogs | extra-large (28) | surface-container-high, level3 |
| Menus | extra-small (4) | surface-container, level2 |
| Chips | small (8) | surface-container-high / семантические container-токены |
| Text fields (outlined) | extra-small (4) | surface |
| Navigation drawer | none (прямой край) | surface-container-low |
| Active nav indicator | full | secondary-container |
| Snackbar | extra-small (4) | inverse-surface, level3 |
| Tables | none | surface; header surface-container |

MD3 tonal elevation: level0=surface, level1=surface-container-low, level2=surface-container, level3=surface-container-high, level4/5=surface-container-highest; тени — минимальные (dialogs/menus/FAB). State layers: hover 8%, focus 12%, pressed 12%, dragged 16% (от on-роли поверх поверхности).

Motion: emphasized easing `cubic-bezier(0.2, 0, 0, 1)`; durations: short 100–200 мс (state layers), medium 250–350 (drawer/dialog), long 400–500 (переходы страниц). `prefers-reduced-motion` — анимации отключаются кроме необходимых (прогресс).

### 1.6 Navigation Drawer

- Ширина 300 (permanent) / 280 (temporary). Permanent при ≥ lg (1200), temporary ниже — со scrim и focus trap.
- Структура: header (логотип + название, title-medium), секции:
  - Основное: Dashboard (DashboardRounded), File Manager (FolderRounded), Converter (SwapHorizRounded), Task Manager (TaskAltRounded), Converter Catalog (ExtensionRounded).
  - Система: Notifications (NotificationsRounded, badge unread), Settings (SettingsRounded), System Overview (MonitorHeartRounded), System Resources (MemoryRounded).
- Пункт: иконка 24 + label-large; высота 56; active indicator — pill full secondary-container; hover/focus state layers.
- Badge активных задач на Task Manager; footer: версия приложения + статус соединения (WS/SSE/polling индикатор).
- Клавиатура: Tab/Shift+Tab, Enter; Esc закрывает temporary; aria-current="page" для активного.

### 1.7 Top App Bar

- Высота 64; surface (при скролле — surface-container, tonal elevation).
- Leading: MenuRounded (открывает drawer на <lg). Title: title-large, усечение.
- Actions (справа): SearchRounded (глобальный поиск файлов), тема (LightModeRounded/DarkModeRounded/SettingsBrightnessRounded для system), NotificationsRounded + badge, аватар/AccountCircleRounded → меню (профиль, API-ключи, выход).
- На страницах с контекстными действиями — additional actions (UploadFileRounded на Files, AddRounded на Converter).
- Все icon-buttons с aria-label и tooltip.

### 1.8 Карточки

Варианты: elevated (level1), filled (surface-container-highest), outlined (outline-variant). Radius 12, padding 16. Структура: header (title-medium + опциональный icon/avatar + overflow MoreVertRounded), content (body-medium), actions (text buttons справа). Метрики Dashboard: display-small значение + label-medium подпись + trend-иконка. Карточки кликабельны целиком там, где ведут к деталям (state layer + cursor).

### 1.9 Таблицы

- MUI Table (без MUI X в v1, D-010): сортировка, выбор, пагинация — собственная реализация поверх TanStack Query.
- Header: sticky, surface-container, label-large on-surface-variant; иконки сортировки ArrowUpwardRounded/ArrowDownwardRounded.
- Строки: 52 px (comfortable) / 40 (dense); divider outline-variant; hover state layer 8%; selected — secondary-container tint.
- Числа right-aligned tabular-nums; даты — относительные + tooltip абсолютные; статусы — чипы (§1.2).
- Пагинация: rows-per-page 25/50/100, cursor-based («Загрузить ещё» или страницы через cursor-стек); счётчик общего числа не требуется (keyset).
- Состояния: skeleton-строки (loading), empty state (иконка 40 + текст + действие), error (inline + Retry).
- Responsive: горизонтальный скролл в контейнере; на <sm таблицы файлов/задач заменяются списком карточек.
- Выбор: чекбоксы (включая select-all на странице), bulk-actions панель сверху (Convert, Download, Move, Trash).
- Клавиатура: стрелки вверх/вниз по строкам, Enter — открыть, Space — выбрать.

### 1.10 Диалоги

- Basic: max-width 560, radius 28, padding 24; headline-small заголовок; body-medium контент; actions справа (text button Cancel + filled Confirm).
- Full-screen на xs для сложных форм (загрузка/конвертация).
- Destructive confirm: error-color confirm button, явный текст последствий («Файл будет удалён безвозвратно»), требуется осознанное действие (без авто-focus на Confirm).
- Focus trap, Esc закрытие, возврат фокуса на инициатора; aria-modal, aria-labelledby.
- Прогресс-диалоги (batch): determinate LinearProgress + сводка; закрытие не отменяет задачу (явная кнопка Cancel).

### 1.11 Snackbar

- Позиция: bottom-center (xs/sm), bottom-left (md+); очередь максимум 3; auto-hide 4 с (error 6 с + действие).
- inverse-surface фон, inverse-on-surface текст; severity-иконки: CheckCircleRounded/ErrorRounded/WarningRounded/InfoRounded с семантическими цветами.
- Действие (text button) и CloseRounded; aria-live="polite" (error — assertive).
- Не перекрывает FAB/основные действия; на мобильных — выше bottom navigation отсутствует (drawer).

### 1.12 Формы

- MUI TextField outlined (radius 4), floating label, helper/error text body-small; error — error-токен + ErrorOutlineRounded в adornment.
- react-hook-form + zod: валидация on blur + on submit; схемы zod переиспользуют типы OpenAPI; серверные validation_error маппятся на поля.
- Select/Autocomplete: форматы (из /converters), профили (с описаниями), папки (дерево); чипы для множественного выбора файлов.
- Switch для настроек; Slider для dpi/качества; RadioGroup для профиля (карточки-описания).
- Кнопки: filled primary submit (loading — CircularProgress 16 + disabled), text cancel; disabled 38% opacity.
- Autosave не используется; явное сохранение + snackbar успеха; предупреждение о несохранённых изменениях при уходе (router blocker).

### 1.13 Состояния загрузки и ошибок

- Route-level Suspense: skeleton layout страницы (не спиннер на весь экран).
- Таблицы/списки: skeleton-строки; карточки: skeleton-блоки.
- Кнопки: spinner inline; фоновые операции: LinearProgress в карточке задачи + stage label.
- Глобальные: offline banner (ConnectionOffRounded) при потере сети; WS-индикатор в drawer footer; degraded-баннер при 503.
- ErrorBoundary на маршрут: карточка ошибки (ReportProblemRounded, сообщение, Retry, Copy request_id).
- API-ошибки: 401 → silent refresh → retry → redirect login; 403/404 → empty state; 429/503 → snackbar с Retry-After countdown; validation → inline поля.
- Empty states осмысленные: иконка 40, заголовок title-medium, подсказка body-medium, primary-действие («Загрузить первый файл»).

### 1.14 Адаптивность

Breakpoints (MUI default): xs <600, sm ≥600, md ≥900, lg ≥1200, xl ≥1536.

- Drawer: permanent ≥lg, temporary <lg.
- Сетки Dashboard/Catalog: 1 колонка (xs), 2 (sm/md), 3 (lg), 4 (xl).
- Таблицы → карточные списки на <sm (Files, Tasks).
- Диалоги full-screen на xs; Top App Bar сворачивает actions в overflow-меню на xs.
- Контент max-width 1440 центрируется на xl; графики ресурсов — responsive containers.
- Touch-таргеты ≥48 dp; hover-эффекты не единственные индикаторы.

### 1.15 Доступность (WCAG 2.1 AA)

- Контраст: текст ≥ 4.5:1, крупные тексты/UI-компоненты ≥ 3:1 (токены проверены для обеих тем).
- Клавиатура: полный обход без мыши; focus-visible ring (primary, 2 px, offset 2); skip-link «К содержимому»; логический tab order.
- Диалоги/меню: focus trap, Esc, возврат фокуса; aria-modal/aria-expanded/aria-current.
- Icon-buttons: aria-label + tooltip; статусные чипы: текстовая метка (не только цвет).
- Live-регионы: snackbar (polite/assertive), прогресс задач (aria-valuenow), уведомления.
- Семантика: заголовки h1–h3 по иерархии, landmarks (nav/main/aside), таблицы с scope/caption.
- prefers-reduced-motion; масштабирование до 200% без потери функциональности; формы с label/error aria-describedby.
- Автотесты: axe-core (@axe-core/playwright) на всех страницах, 0 критических нарушений (этап 18/21).

### 1.16 Система иконок MUI Icons Rounded

Единый источник: `@mui/icons-material` с суффиксом **Rounded** (вариант Rounded обязателен, другие варианты запрещены). Размеры: 20 (inline в тексте), 24 (default UI), 40 (empty states). Цвет — токены ролей (не хардкод).

| Назначение | Иконка |
|------------|--------|
| Dashboard | DashboardRounded |
| File Manager / папка | FolderRounded / FolderOpenRounded |
| Converter | SwapHorizRounded |
| Task Manager | TaskAltRounded |
| Converter Catalog / плагины | ExtensionRounded / HubRounded |
| Notifications | NotificationsRounded / NotificationsActiveRounded |
| Settings | SettingsRounded |
| System Overview | MonitorHeartRounded |
| System Resources | MemoryRounded / SpeedRounded |
| Загрузка / скачивание | UploadFileRounded / DownloadRounded |
| Корзина / восстановление | DeleteRounded / RestoreFromTrashRounded |
| Отмена / повтор | CancelRounded / ReplayRounded |
| Статусы | CheckCircleRounded / ErrorRounded / WarningRounded / InfoRounded / ScheduleRounded / AutorenewRounded / BlockRounded / FactCheckRounded |
| Тема | LightModeRounded / DarkModeRounded / SettingsBrightnessRounded |
| Поиск / меню / закрыть | SearchRounded / MenuRounded / CloseRounded |
| Добавить / ещё / копия | AddRounded / MoreVertRounded / ContentCopyRounded |
| Просмотр | VisibilityRounded |
| Типы файлов | PictureAsPdfRounded / DescriptionRounded / ImageRounded / TableChartRounded / SlideshowRounded / TextSnippetRounded / DocumentScannerRounded (OCR) |
| Система | SecurityRounded / BackupRounded / UpdateRounded / StorageRounded / DnsRounded / BuildRounded |
| Соединение | WifiRounded / WifiOffRounded / CloudDoneRounded / CloudOffRounded |

## 2. Архитектура frontend

### 2.1 Структура

```
frontend/src/
├── app/            # providers (Theme, QueryClient, Router, WS), App, routes
├── features/       # dashboard, files, converter, tasks, catalog, notifications, settings, system
│   └── <feature>/  # pages, components, hooks, api (query keys), schemas
├── shared/
│   ├── theme/      # tokens.ts, light.ts, dark.ts, ThemeProvider
│   ├── api/        # openapi-fetch client, generated schema, error mapping
│   ├── realtime/   # WS manager, SSE fallback, polling, invalidation map
│   ├── ui/         # StatusChip, DataTable, EmptyState, ErrorBoundary, ConfirmDialog, PageHeader
│   ├── i18n/       # ru.ts (единый каталог строк)
│   └── lib/        # format (bytes/dates), tus upload hook, download helper
└── main.tsx
```

### 2.2 Состояние

- **Серверное состояние — TanStack Query**: ключи по сущностям (`['files', {folder, filters}]`, `['job', id]`, `['converters']`, `['system', 'resources']`); staleTime 30 с (списки) / 5 с (живые ресурсы); инвалидация по WS-событиям (карта event.type → query keys).
- **UI-состояние — Zustand**: theme mode, drawer open, toasts queue, table selection, upload panel state. Серверные данные в Zustand не дублируются.
- Оптимистичные обновления: rename/move/trash — с rollback при ошибке; создание задач — без оптимизма (202 + событие).

### 2.3 API-клиент и realtime

- openapi-fetch + сгенерированные типы (`openapi-typescript` из `/api/v1/openapi.json`); единый middleware: Authorization (in-memory access), Idempotency-Key (uuid на mutation), error mapping envelope → типизированные ошибки, 401 → refresh queue.
- Auth: access в памяти; при старте/401 — silent refresh (cookie); logout очищает кэш QueryClient и закрывает WS.
- Realtime-менеджер: WS (ticket) → при обрыве reconnect с backoff (1/2/5/10 с, max 30 с) → после 3 неудач SSE → при недоступности SSE polling REST (10–30 с). Индикатор транспорта в drawer footer. Дедуп по event.id; gap seq → catch-up `/events?after_seq=`.
- Загрузка: tus-js-client (чанки 16 MiB, retry, resume после перезагрузки страницы через fingerprint localStorage); прогресс → upload panel; завершение → ожидание file.ready (WS) → invalidate files.
- Скачивание: авторизованный fetch-stream → blob URL (большие файлы — потоковая запись через StreamSaver-паттерн не вводится; браузерный download с Range-докачкой при обрыве — через повторный запрос; ограничение v1 зафиксировано).

### 2.4 Производительность

- Code splitting по маршрутам (React.lazy); vendor-chunk MUI отдельно.
- Списки — пагинация (виртуализация не вводится в v1); тяжёлые графики — lightweight canvas/SVG через MUI-совместимый рендер без новых обязательных библиотек (графики System Resources — собственная SVG-реализация на токенах; при необходимости Recharts рассматривается отдельным ADR).
- Шрифты self-hosted (@fontsource/roboto), без внешних CDN; изображения превью — lazy.
- Бюджет: initial JS ≤ 350 KB gzip (без MUI vendor — ≤ 250 KB), LCP ≤ 2.5 с на LAN.

### 2.5 i18n

Язык v1 — русский (D-032); все строки в `shared/i18n/ru.ts`, хардкод строк в компонентах запрещён; структура готова к добавлению локалей. Форматы дат/чисел — Intl ru-RU.

## 3. Страницы (все на единой дизайн-системе)

Общий каркас: Navigation Drawer + Top App Bar + content (PageHeader: headline + breadcrumbs + actions). Каждая страница: loading skeleton, empty state, error boundary, адаптив, a11y.

### 3.1 Dashboard (`/`)

- **Назначение:** сводка состояния платформы и быстрый вход в работу.
- **Макет:** сетка карточек 1/2/3/4 колонки.
- **Блоки:**
  1. Метрики: файлов всего / занято места (StorageRounded), активные задачи (TaskAltRounded), успех за 24 ч (CheckCircleRounded, %), очередь (ScheduleRounded).
  2. Quick convert: dropzone (UploadFileRounded) → выбор профиля/формата → POST /jobs → карточка живой задачи.
  3. Последние задачи: таблица 5 строк (статус-чипы, прогресс) → ссылка Task Manager.
  4. Ресурсы: sparkline CPU/RAM/disk (SVG, токены) → ссылка System Resources.
  5. Последние уведомления: 3 шт. → Notifications.
  6. Статус бэкапа (admin): последний успешный local + offsite, возраст → System Overview.
- **Данные:** GET /system/overview, /jobs?limit=5, /notifications?limit=3, /files (counts), WS job.*/notification.created/system.resource_sample.
- **Действия:** quick convert, переходы, dismiss уведомлений.
- **Состояния:** skeleton карточек; empty («Загрузите первый файл»); degraded-баннер.

### 3.2 File Manager (`/files`)

- **Назначение:** управление файлами и папками.
- **Макет:** слева дерево папок (в drawer-content на md+, collapsible на xs), справа таблица/сетка файлов; breadcrumbs; панель bulk-actions при выборе.
- **Функции:**
  - Загрузка: drag-drop + кнопка (tus, прогресс-панель справа снизу: имя, %, скорость, pause/resume/cancel; множественные загрузки очередью).
  - Таблица: имя (иконка типа), размер, изменён, статус сканирования; сортировка/поиск/фильтр по типу; переключатель table/grid (ViewListRounded/GridViewRounded).
  - Grid: карточки-превью (thumbnail WebP), имя, размер.
  - Действия файла: Convert (→ Converter с предвыбранным файлом), Download, Rename, Move (диалог дерева), Trash; bulk: Convert batch, Download, Move, Trash.
  - Preview-панель (справа на lg+, диалог на xs): PDF (iframe sandbox), изображения, текст; метаданные + scan_report; кнопка полного скачивания.
  - Корзина: отдельный фильтр/вкладка (DeleteRounded) с Restore/Purge (confirm).
  - Папки: создать/переименовать/переместить/корзина (context menu MoreVertRounded).
- **Данные:** GET /folders?tree=1, /files, /files/{id}/thumbnail|preview; WS file.*; мутации PATCH/trash/restore.
- **Состояния:** quarantined-файлы — чип карантина + пояснение; upload errors — retry; пустая папка — empty state с UploadFileRounded.
- **Права:** владелец/admin; purge — confirm-диалог с именем файла.

### 3.3 Converter (`/convert`)

- **Назначение:** постановка конвертаций (одиночных и пакетных).
- **Макет:** двухколоночный (xs — одна): слева выбор входа, справа параметры; снизу — активные задачи конвертации.
- **Функции:**
  - Вход: выбор из хранилища (диалог-пикер с поиском) или новая загрузка (tus inline).
  - Целевой формат: Select из capabilities (/converters) для выбранного входа; неподтверждённые пары не показываются.
  - Профиль: RadioGroup-карточки `fidelity_first` / `editable` / `archival` / `compact` с описаниями (QUALITY_ASSURANCE.md §1.2).
  - Опции: accordion per-family (dpi, качество, pdfa, linearize, языки OCR, resize) — только поддержанные плагином.
  - Приоритет: Slider 0–9 (default 5).
  - Batch: список входов (multi-select), политика on_error (continue/fail_fast), сводка N задач.
  - Submit: POST /jobs|/batches (Idempotency-Key) → карточка задачи с живым прогрессом (WS), кнопки Cancel/Retry/Download результатов.
  - Последние конвертации: 5 карточек с verdict-чипами.
- **Данные:** /converters, /files, /jobs; WS job.progress/status_changed/succeeded/failed.
- **Состояния:** unsupported — подсказка доступных целей; admission 503 — banner с Retry-After; quality warn — предупреждение с открытием отчёта.

### 3.4 Task Manager (`/tasks`)

- **Назначение:** наблюдение и управление задачами.
- **Макет:** фильтры-панель (статус, семейство, тип, период, поиск) + таблица; detail-drawer справа (lg+) / full-screen dialog (xs).
- **Таблица:** id (короткий), тип/семейство (иконка), вход (имя файла), статус-чип, прогресс (LinearProgress + stage), приоритет, создан, длительность; live-обновление WS (без мерцания — точечные invalidate).
- **Detail:** timeline стадий (prepare/convert/postprocess/qa/promote), attempts (таблица попыток с ошибками), inputs/outputs (ссылки скачивания), Quality Report viewer (checks-таблица, SSIM, diff-изображения, warnings), error-блок с request_id, действия Cancel/Retry.
- **Batch:** древовидное представление parent → children, сводка прогресса, политика, cancel-all.
- **Данные:** GET /jobs, /jobs/{id}, /jobs/{id}/attempts|quality-report|outputs, /batches/{id}; WS job.*/batch.*.
- **Состояния:** пустая очередь — empty state; отмена — confirm; retry failed — confirm с пояснением.

### 3.5 Converter Catalog (`/catalog`)

- **Назначение:** каталог конвертеров/плагинов и их возможностей.
- **Макет:** сетка карточек плагинов (ExtensionRounded, имя, версия, статус-чип, health).
- **Карточка:** семейство, input→output матрица (чипы форматов), профили, ресурсный класс (RAM/CPU/timeout), verified-статус пар.
- **Detail-диалог:** полный манифест (read-only), capabilities-таблица, health-история, changelog версии.
- **Admin-действия:** Install (upload пакета + sha256), Activate (canary-прогресс), Disable, Update (staged-flow с подтверждением), Uninstall (confirm), Rollback версии.
- **Не-admin:** read-only каталог; admin-кнопки скрыты (не disabled-заглушки).
- **Данные:** GET /converters, /plugins (admin); WS plugin.*.
- **Состояния:** quarantined-плагин — error-чип + причина; canary — прогресс-диалог.

### 3.6 Notifications (`/notifications`)

- **Назначение:** центр уведомлений.
- **Макет:** список, группировка по дням; фильтры (тип, severity, unread); кнопка «Прочитать все».
- **Элемент:** severity-иконка, title (title-small), body (body-medium), время, ссылка на сущность (job/file/plugin/system), unread-индикатор (точка primary).
- **Действия:** клик → переход + mark read; swipe/кнопка dismiss (локально); настройки типов → Settings.
- **Данные:** GET /notifications, POST read/read-all; WS notification.created (badge в drawer/top bar обновляется в реальном времени).
- **Состояния:** пусто — NotificationsNoneRounded empty state; error — retry.

### 3.7 Settings (`/settings`)

- **Назначение:** пользовательские и административные настройки.
- **Макет:** Tabs (label-large): Профиль, Внешний вид, Конвертация, Уведомления, Система (admin), Безопасность (admin).
- **Профиль:** username/email (read-only где нельзя), смена пароля (форма + требования), активные сессии (таблица + revoke), API-ключи (CRUD, one-time secret диалог с Copy, scopes-чипы, revoke confirm).
- **Внешний вид:** тема (light/dark/system карточки), плотность (comfortable/compact), язык (ru, v1).
- **Конвертация:** профиль по умолчанию (один из 4 профилей QA), приоритет по умолчанию, поведение после успеха (уведомление/скачивание).
- **Уведомления:** switches по типам (job_done, job_failed, batch_done, quarantine, resource_alert, backup_failed, update_available, plugin_error).
- **Система (admin):** режим ресурсов (adaptive/performance/conservative), platform ceiling, host memory reserve, cpu/memory usage ceilings, disk free reserve, pressure thresholds (cpu/memory/io), per-job protective caps, per-worker ceilings, dynamic concurrency toggle, monitor interval, recovery hysteresis, manual pause dispatch; retention (корзина/события/бэкапы), расписание бэкапов + offsite-репозиторий, ClamAV mode (required/on; off только dev, запрещён в production), veraPDF toggle, suspicious policy, sanitize toggle; каждое изменение — confirm + аудит-подсказка.
- **Безопасность (admin):** CORS allowlist, rate limits, TLS-режим (read-only инфо), блокировки пользователей (unlock), обновления (check/apply → Update flow).
- **Данные:** /auth/me, /auth/sessions, /auth/api-keys, /settings, /notifications/preferences, /users; мутации PATCH с аудитом.
- **Состояния:** несохранённые изменения — blocker; ошибки валидации inline; admin-секции скрыты для user.

### 3.8 System Overview (`/system`)

- **Назначение:** здоровье и состояние платформы (admin — полно; user — базовое).
- **Макет:** сетка статус-карточек + секции.
- **Блоки:**
  1. Сервисы: api/postgres/redis/tusd/workers/caddy/clamav — статус-чипы (CheckCircle/Error), версии, uptime; clamd down → critical (fail-closed).
  2. Очереди: depth по семействам, running/effective concurrency, dispatch latency.
  3. Бэкапы: последний набор (kind, время, verified) local + offsite (restic check), следующий запуск, результат local/offsite drill; кнопка Manual backup (admin).
  4. Обновления: текущая версия, available, статус последнего обновления/rollback; Update flow (admin).
  5. Плагины: health-сводка, quarantined-алерты.
  6. Последние ошибки: хвост audit/error событий (admin) с request_id.
  7. Наблюдаемость: ссылки на OTel/Prometheus/Grafana если настроены (admin).
- **Данные:** GET /system/overview, /backups, /plugins; WS system.*, backup.*, plugin.*.
- **Состояния:** degraded — warning-баннер с причиной; недоступный сервис — error-карточка + runbook-ссылка.

### 3.9 System Resources (`/system/resources`)

- **Назначение:** адаптивное управление ресурсами (D-042): прозрачность обнаруженных/доступных/бюджетных/фактических значений и ручное управление.
- **Макет:** верх — live-графики (CPU, RAM, Disk I/O, PSI) SVG на токенах, окно 5 мин (WS samples ≤1/2 с); ниже — таблицы, история бюджета, режим и пауза.
- **Блоки:**
  1. Обнаруженные ресурсы хоста vs ресурсы, доступные контейнеру/платформе vs динамический бюджет Document Platform vs фактическое потребление — **четыре различаемых уровня** (карточки/таблица; не смешивать).
  2. Защитные верхние пределы (platform ceiling, per-worker, per-job) и административные limits; режим (adaptive/performance/conservative) — селектор (admin) с описанием.
  3. Нагрузка хоста: CPU/RAM/Disk I/O pressure (some/full), свободное место, swap, процессы; нагрузка соседей и headroom.
  4. Семейства: таблица (очередь, стартовая оценка concurrency, effective concurrency, running, per-job protective max, прогнозируемое/фактическое потребление, isolation mode); admin — edit-диалог protective caps/ceilings (валидация, confirm, аудит).
  5. Admission/Scheduler: текущее состояние (allow/paused/emergency/manual_pause), **причина ограничения запуска новых задач**, последние отказы/ожидания.
  6. История: range-selector (1ч/24ч/7д/90д) + bucket raw/hourly; **история изменения динамического бюджета** и effective concurrency; графики трендов.
  7. Алерты: активные resource_alerts/critical события с порогами и временем; `degraded_observability` и `neighbor_isolation: unverified` предупреждения (честность метрик и границы защиты соседей).
  8. Управление: **ручная пауза выдачи новых задач** (manual_pause_dispatch) и восстановление автоматического режима (admin, confirm).
- **Данные:** GET /system/resources, /system/resources/history (budget/concurrency/usage); WS system.resource_sample/system.budget_changed/resource_alert; PATCH /settings (admin: mode/ceilings/reserves/thresholds/per_job/per_worker/manual_pause).
- **Состояния:** потеря realtime — polling + индикатор; emergency — critical-баннер; недоступные метрики — degraded_observability (без ложной точности); empty history — пояснение retention.

## 4. Тестирование frontend

- **Vitest + Testing Library**: компоненты UI-kit (StatusChip, DataTable, EmptyState, формы), hooks (useUpload, useRealtime), stores, theme-токены (контраст-проверки), error mapping.
- **MSW** (dev, D-009): мок API по OpenAPI-схемам; сценарии 401/429/503/offline.
- **Playwright E2E** (этап 18/21): login/logout, upload (tus resume), convert single/batch, cancel/retry, trash/restore, preview, theme switch, notifications read, settings save, catalog admin-flow, system pages live; axe-core на каждой странице (0 critical).
- Контракт: генерация типов из OpenAPI в CI; рассинхрон схемы — ошибка сборки.
- Визуальная регрессия UI (скриншоты ключевых страниц light/dark) — Playwright snapshots, допуски калибруются.

## 5. Запреты (AGENTS.md, чеклист)

1. Бизнес-логика конвертации/валидации домена — только backend; frontend не принимает решений о маршрутах/качестве.
2. Прямой доступ frontend к БД/Redis/FS — невозможен и запрещён.
3. Хардкод цветов/строк/иконок не-Rounded — запрещён.
4. Токены в localStorage (access) — запрещены; только память + refresh cookie.
5. Конвертация «на клиенте» (canvas-трюки вместо API) — запрещена.
6. Заявления о поддержке форматов в UI без verified-статуса — запрещены.
