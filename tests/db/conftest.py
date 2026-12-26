"""DB integration fixtures — run INSIDE the api container (compose test profile).

Real PostgreSQL 17 on the internal network; role passwords from /run/secrets.
Orchestrated by `make test-db` (stack up -> db-roles -> migrate -> pytest).
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from pathlib import Path

import psycopg
import pytest

# Register ALL tables in the shared metadata regardless of which test files
# run: FK resolution (e.g. files.owner_id -> users.id) must not depend on
# some other test module having imported the missing model first.
import app.models  # noqa: F401

DB_HOST = os.environ.get("DP_DB_HOST", "postgres")
DB_PORT = int(os.environ.get("DP_DB_PORT", "5432"))
DB_NAME = os.environ.get("DP_DB_NAME", "document_platform_test")

DOMAIN_TABLES = [
    "job_inputs",
    "job_outputs",
    "job_attempts",
    "notifications",
    "events",
    "upload_sessions",
    "files",
    "folders",
    "trash_batches",
    "objects",
    "refresh_tokens",
    "api_keys",
    "user_quotas",
    "backups",
    "plugin_versions",
    "plugins",
    "resource_usage_stats",
    "resource_budget_history",
    "resource_samples_hourly",
    "resource_samples",
    "audit_log",
    "settings",
    "jobs",
    "users",
]


def role_password(role: str) -> str:
    return Path(f"/run/secrets/{role}_password").read_text().strip()


def connect(role: str, *, autocommit: bool = True) -> psycopg.Connection:
    return psycopg.connect(
        host=DB_HOST,
        port=DB_PORT,
        dbname=DB_NAME,
        user=role,
        password=role_password(role),
        autocommit=autocommit,
    )


@pytest.fixture(scope="session")
def rw() -> Iterator[psycopg.Connection]:
    with connect("app_rw") as conn:
        yield conn


@pytest.fixture(scope="session")
def migrator() -> Iterator[psycopg.Connection]:
    with connect("app_migrator") as conn:
        yield conn


@pytest.fixture(scope="session")
def ro() -> Iterator[psycopg.Connection]:
    with connect("app_ro") as conn:
        yield conn


@pytest.fixture(scope="session")
def backup() -> Iterator[psycopg.Connection]:
    with connect("backup") as conn:
        yield conn


@pytest.fixture(autouse=True)
def clean_tables(migrator: psycopg.Connection) -> None:
    migrator.execute(f"TRUNCATE {', '.join(DOMAIN_TABLES)} RESTART IDENTITY CASCADE")


@pytest.fixture(autouse=True)
def clean_storage(storage_root: Path) -> None:
    """Reset storage FS state between tests (objects/quarantine/previews/...).

    DB truncation alone is not enough: sealed objects and previews persist on
    disk and would leak across tests (e.g. a deliberately corrupted object).
    """
    import os
    import shutil

    for sub in (
        "objects",
        "quarantine",
        "staging/uploads",
        "trash",
        "metadata/previews",
        "metadata/thumbnails",
        "metadata/locks",
        "work",
    ):
        path = storage_root / sub
        path.mkdir(parents=True, exist_ok=True)
        os.chmod(path, 0o755)
        # Clear CONTENTS, never the mount point itself (bind mounts cannot be
        # rmdir'd from inside the container). Sealed 0555 dirs are made
        # writable first, otherwise cleanup would silently skip them.
        for entry in path.iterdir():
            if entry.is_dir() and not entry.is_symlink():
                for dirpath, _dirnames, _filenames in os.walk(entry):
                    os.chmod(dirpath, 0o755)
                shutil.rmtree(entry)
            else:
                entry.unlink()


@pytest.fixture
def user_id(rw: psycopg.Connection) -> str:
    row = rw.execute(
        "INSERT INTO users (username, password_hash, role, password_changed_at) "
        "VALUES ('testuser', '$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$hash', 'admin', "
        "now() - interval '1 hour') "
        "RETURNING id"
    ).fetchone()
    assert row is not None
    return str(row[0])


@pytest.fixture(scope="session")
def storage_root() -> Path:
    root = Path(os.environ.get("DP_STORAGE_ROOT", "/srv/document-platform"))
    for sub in (
        "staging/uploads",
        "objects",
        "quarantine",
        "trash",
        "metadata/previews",
        "metadata/thumbnails",
        "metadata/locks",
        "work",
        "logs",
    ):
        (root / sub).mkdir(parents=True, exist_ok=True)
    return root


@pytest.fixture(scope="session")
def sm(storage_root: Path) -> Iterator[object]:
    from app.core.config import get_settings
    from app.core.db import create_sync_engine_from_settings, sync_session_factory
    from app.storage.service import StorageManager

    engine = create_sync_engine_from_settings(get_settings())
    manager = StorageManager(storage_root, sync_session_factory(engine))
    yield manager
    engine.dispose()


@pytest.fixture
def clamav_mode(rw: psycopg.Connection) -> object:
    def _set(mode: str) -> None:
        rw.execute(
            "INSERT INTO settings (key, value) VALUES ('security.clamav.mode', %s::jsonb) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value",
            (f'"{mode}"',),
        )

    _set("off")
    return _set
