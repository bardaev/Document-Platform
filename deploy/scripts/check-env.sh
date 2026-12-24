#!/usr/bin/env bash
# Validate required configuration BEFORE compose up.
# Prints clear messages about missing settings WITHOUT printing secret values.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEPLOY_DIR="$(dirname "$SCRIPT_DIR")"
ROOT_DIR="$(dirname "$DEPLOY_DIR")"

errors=0
warn() { printf '[check-env] WARNING: %s\n' "$*"; }
fail() { printf '[check-env] MISSING: %s\n' "$*" >&2; errors=$((errors + 1)); }
ok() { printf '[check-env] ok: %s\n' "$*"; }

# Root .env (non-secret compose configuration).
if [[ ! -f "$ROOT_DIR/.env" ]]; then
  fail ".env not found — copy .env.example to .env (non-secret compose configuration)"
else
  ok ".env present"
fi

# Required secret files (existence and non-emptiness only; values never printed).
for name in pg_password redis_password app.env caddy.env app_rw_password app_migrator_password app_ro_password backup_password jwt_secret jwt_secret_previous internal_hook_token; do
  path="$DEPLOY_DIR/secrets/$name"
  if [[ ! -f "$path" ]]; then
    fail "deploy/secrets/$name not found — run 'make secrets-init' (dev) or create it securely"
  elif [[ ! -s "$path" && "$name" != "app.env" && "$name" != "jwt_secret_previous" ]]; then
    fail "deploy/secrets/$name is empty — regenerate with 'make secrets-init'"
  else
    perms="$(stat -c '%a' "$path")"
    if [[ "$perms" != "600" ]]; then
      warn "deploy/secrets/$name permissions are $perms (expected 600) — run: chmod 600"
    fi
    ok "deploy/secrets/$name present"
  fi
done

# Frontend static bundle served by Caddy.
if [[ ! -f "$ROOT_DIR/frontend/dist/index.html" ]]; then
  fail "frontend/dist/index.html not found — run 'make frontend-build'"
else
  ok "frontend/dist present"
fi

# Storage root: shell environment wins, then .env value, then default.
storage_root="${DP_STORAGE_ROOT:-}"
if [[ -z "$storage_root" && -f "$ROOT_DIR/.env" ]]; then
  storage_root="$(grep -E '^DP_STORAGE_ROOT=' "$ROOT_DIR/.env" | tail -1 | cut -d= -f2-)"
fi
storage_root="${storage_root:-/srv/document-platform}"
if [[ ! -d "$storage_root" ]]; then
  fail "storage root $storage_root does not exist — run 'make storage-init' (requires sudo)"
else
  ok "storage root $storage_root present"
fi

if [[ "$errors" -gt 0 ]]; then
  printf '[check-env] FAILED: %s problem(s) found\n' "$errors" >&2
  exit 1
fi
printf '[check-env] all required configuration present\n'
