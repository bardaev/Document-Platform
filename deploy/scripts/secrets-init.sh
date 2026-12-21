#!/usr/bin/env bash
# Generate LOCAL DEV secrets (idempotent, never overwrites existing files).
# Production secrets are created at deployment (stage 22), not by this script.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SECRETS_DIR="$(dirname "$SCRIPT_DIR")/secrets"

log() { printf '[secrets-init] %s\n' "$*"; }
die() { printf '[secrets-init] ERROR: %s\n' "$*" >&2; exit 1; }

command -v openssl >/dev/null 2>&1 || die "openssl is required"

mkdir -p "$SECRETS_DIR"
chmod 700 "$SECRETS_DIR"

generate_file() {
  local name="$1" bytes="$2"
  local path="$SECRETS_DIR/$name"
  if [[ -e "$path" ]]; then
    log "exists, kept: $name"
    return 0
  fi
  (umask 077; openssl rand -base64 "$bytes" > "$path")
  chmod 600 "$path"
  log "created: $name (dev secret, chmod 600)"
}

generate_file pg_password 32
generate_file redis_password 32
# PostgreSQL role passwords (DATABASE.md §4; stage 2).
generate_file app_rw_password 32
generate_file app_migrator_password 32
generate_file app_ro_password 32
generate_file backup_password 32

if [[ ! -e "$SECRETS_DIR/app.env" ]]; then
  (umask 077; cp "$SECRETS_DIR/app.env.example" "$SECRETS_DIR/app.env")
  chmod 600 "$SECRETS_DIR/app.env"
  log "created: app.env (from template)"
else
  log "exists, kept: app.env"
fi

log "done. These are DEV secrets — never use them in production."
