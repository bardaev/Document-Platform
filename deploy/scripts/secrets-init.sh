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
# Stage 4 (D-044): JWT HS256 signing secret (>=256 bit) and tusd hook token.
generate_file jwt_secret 48
generate_file internal_hook_token 32
# Stage 5.1 (D-045): previous JWT key for rotation grace. Compose mounts the
# file ALWAYS; an empty placeholder means "rotation inactive" and is ignored
# by the app unless DP_JWT_PREVIOUS_KID points at it. See DEPLOYMENT.md §8.
jwt_prev="$SECRETS_DIR/jwt_secret_previous"
if [[ -e "$jwt_prev" ]]; then
  log "exists, kept: jwt_secret_previous"
else
  (umask 077; : > "$jwt_prev")
  chmod 600 "$jwt_prev"
  log "created placeholder (empty): jwt_secret_previous"
fi

# Derived Caddy env-file (stage 4, D-044): Caddy injects X-Internal-Token into
# tus requests. Caddy runs with cap_drop ALL (no DAC_OVERRIDE), so it cannot
# read the raw 0600 secret file owned by another uid — the token is delivered
# via env_file, the same mechanism as app.env. Never committed (gitignored).
caddy_env="$SECRETS_DIR/caddy.env"
token_value="$(cat "$SECRETS_DIR/internal_hook_token")"
if [[ ! -e "$caddy_env" ]] || [[ "$(cat "$caddy_env")" != "INTERNAL_HOOK_TOKEN=$token_value" ]]; then
  (umask 077; printf 'INTERNAL_HOOK_TOKEN=%s\n' "$token_value" > "$caddy_env")
  chmod 600 "$caddy_env"
  log "created/updated: caddy.env (derived from internal_hook_token)"
else
  log "exists, kept: caddy.env"
fi

if [[ ! -e "$SECRETS_DIR/app.env" ]]; then
  (umask 077; cp "$SECRETS_DIR/app.env.example" "$SECRETS_DIR/app.env")
  chmod 600 "$SECRETS_DIR/app.env"
  log "created: app.env (from template)"
else
  log "exists, kept: app.env"
fi

log "done. These are DEV secrets — never use them in production."
