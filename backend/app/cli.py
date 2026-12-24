"""Operational CLI (stage 2): migrations, settings seed, bootstrap-admin, storage check.

Migrations run as app_migrator; seed/bootstrap as app_rw. Nothing runs
automatically at API startup — every command is explicit.
"""

from __future__ import annotations

import argparse
import getpass
import re
import sys
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import func, insert, select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.auth.models import User
from app.core.config import Settings, get_settings
from app.core.db import create_sync_engine_from_settings, sync_session_factory
from app.core.passwords import hash_password, verify_password
from app.core.secrets import SecretError, read_secret_file
from app.core.settings_defaults import default_settings
from app.core.settings_model import Setting
from app.core.storage_check import check_storage_dirs

_USERNAME_RE = re.compile(r"^[A-Za-z0-9._-]{3,64}$")
_BACKEND_DIR = Path(__file__).resolve().parents[1]


def _alembic_config() -> Config:
    cfg = Config(str(_BACKEND_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_BACKEND_DIR / "migrations"))
    return cfg


def cmd_migrate() -> int:
    command.upgrade(_alembic_config(), "head")
    return 0


def cmd_current() -> int:
    command.current(_alembic_config(), verbose=True)
    return 0


def cmd_heads() -> int:
    command.heads(_alembic_config(), verbose=True)
    return 0


def cmd_seed_settings() -> int:
    settings = get_settings()
    engine = create_sync_engine_from_settings(settings)
    defaults = default_settings()
    with sync_session_factory(engine)() as session:
        # Count before/after: psycopg rowcount is unreliable (-1) for
        # INSERT ... ON CONFLICT DO NOTHING.
        before = session.execute(select(func.count()).select_from(Setting)).scalar_one()
        for key, value in defaults.items():
            stmt = (
                pg_insert(Setting)
                .values(key=key, value=value)
                .on_conflict_do_nothing(index_elements=["key"])
            )
            session.execute(stmt)
        session.commit()
        after = session.execute(select(func.count()).select_from(Setting)).scalar_one()
    engine.dispose()
    inserted = after - before
    print(f"settings seed: {inserted} inserted, {len(defaults) - inserted} already present (kept)")
    return 0


def _resolve_bootstrap_password(settings: Settings, password_file: str | None) -> str:
    if password_file:
        return read_secret_file(Path(password_file))
    if settings.bootstrap_admin_password_file is not None:
        return read_secret_file(settings.bootstrap_admin_password_file)
    if settings.bootstrap_admin_password is not None:
        return settings.bootstrap_admin_password.get_secret_value()
    if sys.stdin.isatty():
        password = getpass.getpass("Admin password: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            raise SecretError("password confirmation mismatch")
        if not password:
            raise SecretError("empty password is not allowed")
        return password
    raise SecretError(
        "no password source: use --password-file, DP_BOOTSTRAP_ADMIN_PASSWORD_FILE, "
        "DP_BOOTSTRAP_ADMIN_PASSWORD or an interactive terminal"
    )


def cmd_bootstrap_admin(username: str | None, password_file: str | None) -> int:
    settings = get_settings()
    username = username or settings.bootstrap_admin_username
    if not username or not _USERNAME_RE.match(username):
        print(
            "ERROR: username must match [A-Za-z0-9._-]{3,64} "
            "(--username or DP_BOOTSTRAP_ADMIN_USERNAME)",
            file=sys.stderr,
        )
        return 1
    engine = create_sync_engine_from_settings(settings)
    try:
        with sync_session_factory(engine)() as session:
            existing = session.execute(
                select(User).where(User.username == username)
            ).scalar_one_or_none()
            if existing is not None:
                if existing.role == "admin":
                    print(f"admin '{username}' already exists — not modified")
                    return 0
                print(
                    f"ERROR: username '{username}' already exists with role '{existing.role}' "
                    "(admin required) — conflict; existing user not modified",
                    file=sys.stderr,
                )
                return 1
            try:
                password = _resolve_bootstrap_password(settings, password_file)
            except SecretError as exc:
                print(f"ERROR: {exc}", file=sys.stderr)
                return 1
            password_hash = hash_password(password)
            session.execute(
                insert(User).values(username=username, password_hash=password_hash, role="admin")
            )
            session.commit()
            created = session.execute(select(User).where(User.username == username)).scalar_one()
            verified = created.role == "admin" and verify_password(created.password_hash, password)
            del password
            if not verified:
                print("ERROR: post-creation verification failed", file=sys.stderr)
                return 1
    finally:
        engine.dispose()
    print(f"admin '{username}' created and verified (role=admin, Argon2id)")
    return 0


def cmd_check_storage() -> int:
    settings = get_settings()
    problems = check_storage_dirs(settings.storage_root)
    if problems:
        for problem in problems:
            print(f"STORAGE PROBLEM: {problem}", file=sys.stderr)
        return 1
    print(f"storage directories ok: {settings.storage_root}")
    return 0


def _storage_manager() -> object:
    from app.core.config import get_settings
    from app.core.db import create_sync_engine_from_settings, sync_session_factory
    from app.storage.scan.clamav import ClamdInstreamClient
    from app.storage.service import StorageManager

    settings = get_settings()
    engine = create_sync_engine_from_settings(settings)
    scanner = None
    if settings.clamav_host:
        scanner = ClamdInstreamClient(settings.clamav_host, settings.clamav_port)
    return StorageManager(
        settings.storage_root, sync_session_factory(engine), clamav_scanner=scanner
    )


def cmd_storage_gc() -> int:
    from app.storage.service import StorageManager

    manager: StorageManager = _storage_manager()  # type: ignore[assignment]
    report = manager.gc()
    print(report.model_dump_json())
    return 0


def cmd_storage_integrity(sample: int | None, fix_safe_orphans: bool) -> int:
    from app.storage.service import StorageManager

    manager: StorageManager = _storage_manager()  # type: ignore[assignment]
    report = manager.integrity_sweep(sample=sample, fix_safe_orphans=fix_safe_orphans)
    print(report.model_dump_json())
    return 0 if not report.errors else 1


def cmd_storage_cleanup() -> int:
    from app.storage.service import StorageManager

    manager: StorageManager = _storage_manager()  # type: ignore[assignment]
    staging = manager.cleanup_staging()
    work = manager.cleanup_work_orphans()
    purged = manager.purge_expired_trash()
    print(
        f"staging removed={staging.removed} work removed={work.removed} trash purged={len(purged)}"
    )
    return 0


def cmd_storage_preview(sha: str, format_key: str, thumbnail: bool) -> int:
    from app.storage.service import StorageManager

    manager: StorageManager = _storage_manager()  # type: ignore[assignment]
    result = (
        manager.generate_thumbnail(sha, format_key)
        if thumbnail
        else manager.generate_preview(sha, format_key)
    )
    print(result.model_dump_json())
    return 0 if result.status in ("generated", "exists") else 1


def cmd_mint_access_token(username: str, ttl_minutes: int) -> int:
    """Operator token issuance for CLI tooling (admin side; no refresh cookie).

    Uses the current JWT key (kid in header/claims, D-045). The token is
    printed to stdout for the operator; it is never logged.
    """
    from sqlalchemy import select

    from app.auth.models import User
    from app.auth.service import load_jwt_keyring, mint_access_token
    from app.core.config import get_settings
    from app.core.db import create_sync_engine_from_settings, sync_session_factory

    settings = get_settings()
    keyring = load_jwt_keyring(settings)
    engine = create_sync_engine_from_settings(settings)
    with sync_session_factory(engine)() as session:
        user = session.execute(select(User).where(User.username == username)).scalar_one_or_none()
        if user is None or not user.is_active:
            print("ERROR: user not found or inactive", file=sys.stderr)
            return 1
        token = mint_access_token(user, keyring, ttl_minutes=ttl_minutes)
    print(token)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="app.cli", description="Document Platform operational CLI"
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("migrate", help="alembic upgrade head (as app_migrator)")
    sub.add_parser("current", help="show current migration revision")
    sub.add_parser("heads", help="show migration heads (must be exactly one)")
    sub.add_parser("seed-settings", help="idempotent initial settings defaults")
    p_admin = sub.add_parser("bootstrap-admin", help="create the first admin (idempotent)")
    p_admin.add_argument("--username", default=None)
    p_admin.add_argument("--password-file", default=None)
    sub.add_parser("check-storage", help="verify storage directories exist and are accessible")
    sub.add_parser("storage-gc", help="GC mark-and-sweep (grace period from settings)")
    p_integrity = sub.add_parser("storage-integrity", help="FS<->DB integrity sweep")
    p_integrity.add_argument("--sample", type=int, default=None)
    p_integrity.add_argument("--fix-safe-orphans", action="store_true")
    sub.add_parser("storage-cleanup", help="expired staging + orphan workdirs + retention trash")
    p_preview = sub.add_parser("storage-preview", help="generate preview/thumbnail for an object")
    p_preview.add_argument("--sha", required=True)
    p_preview.add_argument("--format", required=True, dest="format_key")
    p_preview.add_argument("--thumbnail", action="store_true")
    p_mint = sub.add_parser(
        "mint-access-token", help="issue a short-lived access JWT (stage-4 stopgap, D-044)"
    )
    p_mint.add_argument("--username", required=True)
    p_mint.add_argument("--ttl-minutes", type=int, default=15)
    args = parser.parse_args(argv)
    try:
        if args.command == "migrate":
            return cmd_migrate()
        if args.command == "current":
            return cmd_current()
        if args.command == "heads":
            return cmd_heads()
        if args.command == "seed-settings":
            return cmd_seed_settings()
        if args.command == "bootstrap-admin":
            return cmd_bootstrap_admin(args.username, args.password_file)
        if args.command == "check-storage":
            return cmd_check_storage()
        if args.command == "storage-gc":
            return cmd_storage_gc()
        if args.command == "storage-integrity":
            return cmd_storage_integrity(args.sample, args.fix_safe_orphans)
        if args.command == "storage-cleanup":
            return cmd_storage_cleanup()
        if args.command == "storage-preview":
            return cmd_storage_preview(args.sha, args.format_key, args.thumbnail)
        if args.command == "mint-access-token":
            return cmd_mint_access_token(args.username, args.ttl_minutes)
    except SecretError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(main())
