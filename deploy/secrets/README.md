# deploy/secrets — локальные секреты (НИКОГДА не коммитятся)

Каталог исключён из Git (`.gitignore`). В репозитории хранятся только шаблоны
(`*.example`) и `.env.example` в корне.

## Файлы этапа 1

| Файл | Назначение | Генерация |
|------|-----------|-----------|
| `pg_password` | пароль PostgreSQL (POSTGRES_PASSWORD_FILE) | `openssl rand -base64 32` |
| `redis_password` | пароль Redis (requirepass) | `openssl rand -base64 32` |
| `app.env` | env-файл API (не-secret конфигурация; секреты — отдельными файлами ниже) | из `app.env.example` |

## Файлы этапов 2–4

| Файл | Назначение | Генерация |
|------|-----------|-----------|
| `app_rw_password`, `app_migrator_password`, `app_ro_password`, `backup_password` | пароли ролей PostgreSQL (DATABASE.md §4) | `openssl rand -base64 32` |
| `jwt_secret` | HS256-подпись access JWT, текущий ключ keyring (≥256 бит, D-006/D-044/D-045); `DP_JWT_SECRET_FILE` | `openssl rand -base64 48` |
| `jwt_secret_previous` | предыдущий JWT-ключ на grace-период ротации (D-045); пустой placeholder по умолчанию, активируется `DP_JWT_PREVIOUS_KID` (DEPLOYMENT §8) | `cp jwt_secret jwt_secret_previous` перед ротацией |
| `internal_hook_token` | shared-secret tusd hooks → API (`X-Internal-Token`, D-044); `DP_INTERNAL_HOOK_TOKEN_FILE` | `openssl rand -base64 32` |
| `caddy.env` | derived env-file Caddy: `INTERNAL_HOOK_TOKEN=<значение internal_hook_token>` (Caddy с cap_drop ALL не читает raw 0600-файл другого uid; механизм env_file как у app.env) | генерируется secrets-init из `internal_hook_token` |
| `bootstrap_admin_password` | пароль первого admin (CLI bootstrap-admin) | менеджер паролей / `openssl rand -base64 24` |

Создание dev-секретов: `make secrets-init` (идемпотентно, не перезаписывает
существующие файлы, chmod 600). Это **dev-секреты**, не production.

## Правила (SECURITY.md §14, DEPLOYMENT.md §5)

- chmod 600, владелец — пользователь деплоя; в production — root/10001.
- Секреты не попадают в compose-переменные, логи, бэкапы и Git.
- Production-секреты генерируются при развёртывании (этап 22) и ротируются
  после первого запуска; bootstrap-пароль меняется.
- Отсутствующие обязательные файлы проверяются `make config-check`
  (deploy/scripts/check-env.sh) до запуска compose.