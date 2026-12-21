"""Database core: declarative Base, engines and session factories (D-003).

Single driver psycopg3 for both async (API) and sync (Worker/migrations) usage.
Engines are created from Settings; passwords come from secret files and are
never logged. Alembic is the only schema mechanism (no create_all at startup).
"""

from __future__ import annotations

from urllib.parse import quote_plus

from sqlalchemy import Engine, MetaData, create_engine
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app.core.config import Settings
from app.core.secrets import SecretError, read_secret_file

NAMING_CONVENTION = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING_CONVENTION)


def database_url(settings: Settings, *, migrator: bool = False) -> str:
    user = settings.db_migrator_user if migrator else settings.db_user
    password_file = settings.db_migrator_password_file if migrator else settings.db_password_file
    if password_file is None:
        role = "migrator" if migrator else "runtime"
        raise SecretError(
            f"database password file for {role} role is not configured "
            "(DP_DB_PASSWORD_FILE / DP_DB_MIGRATOR_PASSWORD_FILE)"
        )
    password = read_secret_file(password_file)
    return (
        f"postgresql+psycopg://{quote_plus(user)}:{quote_plus(password)}"
        f"@{settings.db_host}:{settings.db_port}/{settings.db_name}"
    )


def create_async_engine_from_settings(settings: Settings) -> AsyncEngine:
    return create_async_engine(
        database_url(settings),
        echo=settings.db_echo,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_s,
    )


def create_sync_engine_from_settings(settings: Settings, *, migrator: bool = False) -> Engine:
    return create_engine(
        database_url(settings, migrator=migrator),
        echo=settings.db_echo,
        pool_pre_ping=True,
        pool_size=settings.db_pool_size,
        max_overflow=settings.db_max_overflow,
        pool_timeout=settings.db_pool_timeout_s,
    )


def async_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


def sync_session_factory(engine: Engine) -> sessionmaker[Session]:
    return sessionmaker(engine, expire_on_commit=False)
