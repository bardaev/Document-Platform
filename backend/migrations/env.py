"""Alembic environment: migrations run as app_migrator (DATABASE.md §4).

URL is built from Settings + secret file at runtime; never stored in alembic.ini.
Schema changes happen ONLY through Alembic (no create_all at API startup).
"""

from __future__ import annotations

from alembic import context

from app.core.config import get_settings
from app.core.db import create_sync_engine_from_settings, database_url
from app.models import target_metadata

config = context.config
# The URL is NEVER written into the ini config: configparser interpolation
# breaks on %-encoded passwords and could leak the value into error messages.


def run_migrations_offline() -> None:
    context.configure(
        url=database_url(get_settings(), migrator=True),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    connectable = create_sync_engine_from_settings(get_settings(), migrator=True)
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
        )
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
