#!/usr/bin/env bash
# Idempotent preparation of the Document Platform storage root (DEPLOYMENT.md §2).
#
#   /srv/document-platform/{staging/uploads,objects,quarantine,trash,metadata,work,backups,logs}
#
# Guarantees:
# - never deletes or overwrites existing content;
# - creates only missing directories;
# - changes owner/permissions of an existing directory ONLY if it is already
#   owned by the target service uid, or is an empty directory adopted by root
#   during system install; anything else is reported as a mismatch (exit 2)
#   and left untouched;
# - dry-run prints planned actions and changes nothing;
# - system install (user creation, ownership 10001:10001) requires root and must
#   be invoked explicitly (e.g. `sudo make storage-init`); it is never run
#   automatically during image builds.
#
# Exit codes: 0 ok/idempotent no-op; 1 usage/privilege/conflict error;
#             2 existing-directory mismatches need administrator attention.
set -euo pipefail

ROOT="/srv/document-platform"
TARGET_UID=10001
TARGET_GID=10001
SERVICE_USER="document-platform"
DRY_RUN=0
CREATE_USER=1

DIRS=(
  "staging/uploads:0750"
  "objects:0750"
  "quarantine:0750"
  "trash:0750"
  "metadata:0750"
  "work:0750"
  "backups:0700"
  "logs:0750"
)

log() { printf '[prepare-storage] %s\n' "$*"; }
die() { printf '[prepare-storage] ERROR: %s\n' "$*" >&2; exit 1; }

usage() {
  cat <<'EOF'
Usage: prepare-storage.sh [OPTIONS]
  --root DIR     storage root (default /srv/document-platform)
  --uid N        service uid (default 10001)
  --gid N        service gid (default 10001)
  --no-user      do not create/verify the system user (unprivileged/dev mode)
  --dry-run      print planned actions, change nothing
  --help         this help
System install requires root: sudo prepare-storage.sh
Unprivileged mode (tests/dev): --no-user --uid "$(id -u)" --gid "$(id -g)" --root <tmp dir>
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --root) ROOT="${2:?--root needs a value}"; shift 2 ;;
    --uid) TARGET_UID="${2:?--uid needs a value}"; shift 2 ;;
    --gid) TARGET_GID="${2:?--gid needs a value}"; shift 2 ;;
    --no-user) CREATE_USER=0; shift ;;
    --dry-run) DRY_RUN=1; shift ;;
    --help) usage; exit 0 ;;
    *) usage >&2; die "unknown option: $1" ;;
  esac
done

[[ "$TARGET_UID" =~ ^[0-9]+$ ]] || die "--uid must be numeric"
[[ "$TARGET_GID" =~ ^[0-9]+$ ]] || die "--gid must be numeric"

CURRENT_UID="$(id -u)"
CURRENT_GID="$(id -g)"

if [[ "$CURRENT_UID" -ne 0 ]]; then
  if [[ "$CREATE_USER" -eq 1 || "$TARGET_UID" != "$CURRENT_UID" || "$TARGET_GID" != "$CURRENT_GID" ]]; then
    die "system install requires root (run with sudo). Unprivileged mode: --no-user --uid $CURRENT_UID --gid $CURRENT_GID --root <your dir>"
  fi
fi

run() {
  if [[ "$DRY_RUN" -eq 1 ]]; then
    printf '[prepare-storage] DRY-RUN: %s\n' "$*"
  else
    "$@"
  fi
}

# --- service user/group (system install only) ---
if [[ "$CREATE_USER" -eq 1 ]]; then
  if getent group "$SERVICE_USER" >/dev/null 2>&1; then
    existing_gid="$(getent group "$SERVICE_USER" | cut -d: -f3)"
    [[ "$existing_gid" == "$TARGET_GID" ]] || die "group $SERVICE_USER exists with gid $existing_gid (expected $TARGET_GID); resolve manually, not changing it"
    log "group $SERVICE_USER exists (gid $existing_gid)"
  else
    if getent group "$TARGET_GID" >/dev/null 2>&1; then
      die "gid $TARGET_GID is already used by another group; choose a free gid with --gid"
    fi
    run groupadd --gid "$TARGET_GID" "$SERVICE_USER"
    log "group $SERVICE_USER created (gid $TARGET_GID)"
  fi
  if getent passwd "$SERVICE_USER" >/dev/null 2>&1; then
    existing_uid="$(getent passwd "$SERVICE_USER" | cut -d: -f3)"
    [[ "$existing_uid" == "$TARGET_UID" ]] || die "user $SERVICE_USER exists with uid $existing_uid (expected $TARGET_UID); resolve manually, not changing it"
    log "user $SERVICE_USER exists (uid $existing_uid)"
  else
    if getent passwd "$TARGET_UID" >/dev/null 2>&1; then
      die "uid $TARGET_UID is already used by another user; choose a free uid with --uid"
    fi
    run useradd --uid "$TARGET_UID" --gid "$TARGET_GID" --no-create-home --shell /usr/sbin/nologin "$SERVICE_USER"
    log "user $SERVICE_USER created (uid $TARGET_UID)"
  fi
fi

# --- storage root and directories ---
mismatches=0

prepare_dir() {
  local path="$1" mode="$2"
  if [[ ! -e "$path" ]]; then
    run mkdir -p "$path"
    run chown "$TARGET_UID:$TARGET_GID" "$path"
    run chmod "$mode" "$path"
    log "created: $path ($TARGET_UID:$TARGET_GID, $mode)"
    return 0
  fi
  if [[ ! -d "$path" ]]; then
    log "MISMATCH: $path exists but is not a directory — left untouched"
    mismatches=$((mismatches + 1))
    return 0
  fi
  local owner_uid owner_gid perms
  owner_uid="$(stat -c '%u' "$path")"
  owner_gid="$(stat -c '%g' "$path")"
  perms="$(stat -c '%a' "$path")"
  local empty=0
  if [[ -z "$(ls -A "$path" 2>/dev/null)" ]]; then empty=1; fi

  if [[ "$owner_uid" == "$TARGET_UID" && "$owner_gid" == "$TARGET_GID" ]]; then
    if [[ "$perms" != "$mode" ]]; then
      run chmod "$mode" "$path"
      log "fixed permissions: $path ($perms -> $mode)"
    else
      log "ok: $path"
    fi
    return 0
  fi
  if [[ "$empty" -eq 1 && "$CURRENT_UID" -eq 0 ]]; then
    run chown "$TARGET_UID:$TARGET_GID" "$path"
    run chmod "$mode" "$path"
    log "adopted empty directory: $path ($TARGET_UID:$TARGET_GID, $mode)"
    return 0
  fi
  log "MISMATCH: $path owner $owner_uid:$owner_gid perms $perms (expected $TARGET_UID:$TARGET_GID $mode) — NOT modified (non-empty or unprivileged); resolve manually"
  mismatches=$((mismatches + 1))
}

prepare_dir "$ROOT" "0750"
for entry in "${DIRS[@]}"; do
  prepare_dir "$ROOT/${entry%%:*}" "${entry##*:}"
done

if [[ "$mismatches" -gt 0 ]]; then
  log "finished with $mismatches mismatch(es) requiring administrator attention (no data touched)"
  exit 2
fi
if [[ "$DRY_RUN" -eq 1 ]]; then
  log "dry-run complete — nothing was changed"
else
  log "storage root ready: $ROOT"
fi
