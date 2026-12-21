"""Full downgrade/upgrade cycle (runs last; restores schema + defaults)."""

from __future__ import annotations

import psycopg
from alembic import command
from alembic.config import Config

from app.cli import cmd_seed_settings

from .conftest import DOMAIN_TABLES

ALEMBIC_CFG = Config("/app/alembic.ini")


def test_downgrade_base_and_upgrade_head(migrator: psycopg.Connection) -> None:
    command.downgrade(ALEMBIC_CFG, "base")
    tables = {
        r[0]
        for r in migrator.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        ).fetchall()
    }
    assert not (set(DOMAIN_TABLES) & tables)
    enums = migrator.execute(
        "SELECT count(*) FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
        "WHERE n.nspname = 'public' AND t.typtype = 'e'"
    ).fetchone()[0]
    assert enums == 0
    command.upgrade(ALEMBIC_CFG, "head")
    tables = {
        r[0]
        for r in migrator.execute(
            "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
        ).fetchall()
    }
    assert set(DOMAIN_TABLES) <= tables
    assert cmd_seed_settings() == 0
