# deploy/secrets — локальные секреты (НИКОГДА не коммитятся)

Каталог исключён из Git (`.gitignore`). В репозитории хранятся только шаблоны
(`*.example`) и `.env.example` в корне.

## Файлы этапа 1

| Файл | Назначение | Генерация |
|------|-----------|-----------|
| `pg_password` | пароль PostgreSQL (POSTGRES_PASSWORD_FILE) | `openssl rand -base64 32` |
| `redis_password` | пароль Redis (requirepass) | `openssl rand -base64 32` |
| `app.env` | env-файл API (секреты будущих этапов: JWT, hook-token и т.д.) | из `app.env.example` |

Создание dev-секретов: `make secrets-init` (идемпотентно, не перезаписывает
существующие файлы, chmod 600). Это **dev-секреты**, не production.

## Правила (SECURITY.md §14, DEPLOYMENT.md §5)

- chmod 600, владелец — пользователь деплоя; в production — root/10001.
- Секреты не попадают в compose-переменные, логи, бэкапы и Git.
- Production-секреты генерируются при развёртывании (этап 22) и ротируются
  после первого запуска; bootstrap-пароль меняется.
- Отсутствующие обязательные файлы проверяются `make config-check`
  (deploy/scripts/check-env.sh) до запуска compose.