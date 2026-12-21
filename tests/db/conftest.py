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
    "objects",
    "refresh_tokens",
    "api_keys",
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


@pytest.fixture
def user_id(rw: psycopg.Connection) -> str:
    row = rw.execute(
        "INSERT INTO users (username, password_hash, role) "
        "VALUES ('testuser', '$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$hash', 'admin') "
        "RETURNING id"
    ).fetchone()
    assert row is not None
    return str(row[0])
