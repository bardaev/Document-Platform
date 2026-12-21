#!/usr/bin/env bash
# Bootstrap PostgreSQL roles (DATABASE.md §4) as the DB admin (postgres).
# Separate from Alembic: migrations run afterwards as app_migrator, never as
# postgres. Passwords are read from secret files mounted into the postgres
# container (/run/secrets/*) — never passed in argv or stored in SQL files.
#
# Usage: db-roles.sh <compose command...>
#   e.g. db-roles.sh docker compose --env-file .env -f deploy/compose/compose.yml -f deploy/compose/compose.dev.yml
#
# Idempotent: creates missing roles, (re)sets passwords from the secret files,
# enforces NOSUPERUSER NOCREATEDB NOCREATEROLE, grants schema usage and default
# privileges for future tables created by app_migrator.
set -euo pipefail

if [[ $# -lt 3 ]]; then
  echo "Usage: $0 <compose command...>" >&2
  exit 1
fi

log() { printf '[db-roles] %s\n' "$*"; }

# Schema grants are per-database: connect to the actual application database
# (POSTGRES_DB inside the container), not the default 'postgres' database.
DB_NAME="$("$@" exec -T postgres sh -c 'printf %s "$POSTGRES_DB"')"
if [[ -z "$DB_NAME" ]]; then
  DB_NAME="postgres"
fi
log "target database: $DB_NAME"

"$@" exec -T postgres psql -U postgres -d "$DB_NAME" -v ON_ERROR_STOP=1 <<'SQL'
\set rw_pass `cat /run/secrets/app_rw_password`
\set migrator_pass `cat /run/secrets/app_migrator_password`
\set ro_pass `cat /run/secrets/app_ro_password`
\set backup_pass `cat /run/secrets/backup_password`
SELECT current_database() AS dbname \gset

DO $$
BEGIN
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app_rw') THEN
    CREATE ROLE app_rw LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app_migrator') THEN
    CREATE ROLE app_migrator LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'app_ro') THEN
    CREATE ROLE app_ro LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
  END IF;
  IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'backup') THEN
    CREATE ROLE backup LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE;
  END IF;
END $$;

ALTER ROLE app_rw WITH LOGIN PASSWORD :'rw_pass' NOSUPERUSER NOCREATEDB NOCREATEROLE;
ALTER ROLE app_migrator WITH LOGIN PASSWORD :'migrator_pass' NOSUPERUSER NOCREATEDB NOCREATEROLE;
ALTER ROLE app_ro WITH LOGIN PASSWORD :'ro_pass' NOSUPERUSER NOCREATEDB NOCREATEROLE;
ALTER ROLE backup WITH LOGIN PASSWORD :'backup_pass' NOSUPERUSER NOCREATEDB NOCREATEROLE;

GRANT CONNECT ON DATABASE :"dbname" TO app_rw, app_migrator, app_ro, backup;

-- app_migrator: DDL owner for Alembic. Runtime roles: no CREATE on schema.
GRANT USAGE, CREATE ON SCHEMA public TO app_migrator;
GRANT USAGE ON SCHEMA public TO app_rw, app_ro, backup;
REVOKE CREATE ON SCHEMA public FROM app_rw, app_ro, backup;

-- Default privileges for FUTURE objects created by app_migrator.
-- Table-level grants for existing objects are applied by the migration itself.
-- NOTE: append-only exceptions are enforced per-migration and must be repeated
-- for any future audit-like table: audit_log (no UPDATE/DELETE for app_rw) and
-- events (no DELETE; UPDATE only on the published_at column, DATABASE.md §3.11).
ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public
  GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO app_rw;
ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public
  GRANT USAGE, SELECT ON SEQUENCES TO app_rw;
ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public
  GRANT SELECT ON TABLES TO app_ro, backup;
ALTER DEFAULT PRIVILEGES FOR ROLE app_migrator IN SCHEMA public
  GRANT SELECT ON SEQUENCES TO app_ro, backup;
SQL

log "roles bootstrapped: app_rw, app_migrator, app_ro, backup (no superuser)"
log "next: run migrations as app_migrator (make migrate), then seed-settings"
