"""folders tree schema, active-name uniqueness and DB cycle guard

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-26 00:00:00.000000+00:00

Stage 5.4.3 (architecture §4.1/§8/§12/§19): add folder trash/deleted columns,
legacy trashed-folder batches, active-only partial unique names, list/trash
indexes and the folders_no_cycle trigger. Existing file release markers and
file statuses are untouched. Folder batch rows created by this migration are
reused idempotently if a downgrade/upgrade cycle is repeated.

Downgrade drops the trigger/function, indexes, partial unique, checks and the
new folder columns, recreating uq_folders_owner_parent_name only after a
duplicate-name precheck. Folder rows, files and existing file batches are
preserved; folder provenance columns are lost by design.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_FOLDERS_NO_CYCLE_SQL = r"""
CREATE OR REPLACE FUNCTION folders_no_cycle() RETURNS trigger
LANGUAGE plpgsql AS $$
DECLARE
    cur uuid;
    cur_parent uuid;
    cur_owner uuid;
    seen uuid[] := ARRAY[]::uuid[];
    depth integer := 0;
BEGIN
    IF TG_OP = 'UPDATE' AND NEW.owner_id <> OLD.owner_id THEN
        IF EXISTS (
            SELECT 1 FROM folders
            WHERE parent_id = NEW.id AND owner_id <> NEW.owner_id
        ) THEN
            RAISE EXCEPTION 'folder owner mismatch with children'
                USING ERRCODE = '23514';
        END IF;
    END IF;

    IF NEW.parent_id IS NULL THEN
        RETURN NEW;
    END IF;
    IF NEW.parent_id = NEW.id THEN
        RAISE EXCEPTION 'folder cycle detected: self reference'
            USING ERRCODE = '23514';
    END IF;

    cur := NEW.parent_id;
    LOOP
        IF cur = NEW.id THEN
            RAISE EXCEPTION 'folder cycle detected'
                USING ERRCODE = '23514';
        END IF;
        IF cur = ANY(seen) THEN
            RAISE EXCEPTION 'folder cycle detected in existing ancestry'
                USING ERRCODE = '23514';
        END IF;
        seen := array_append(seen, cur);
        depth := depth + 1;
        IF depth > 10000 THEN
            RAISE EXCEPTION 'folder hierarchy depth limit exceeded'
                USING ERRCODE = '23514';
        END IF;

        SELECT f.parent_id, f.owner_id
          INTO cur_parent, cur_owner
          FROM folders f
         WHERE f.id = cur
           FOR SHARE;
        IF NOT FOUND THEN
            -- The FK constraint reports the missing parent; nothing to walk.
            RETURN NEW;
        END IF;
        IF cur_owner <> NEW.owner_id THEN
            RAISE EXCEPTION 'cross-owner folder parent is not allowed'
                USING ERRCODE = '23514';
        END IF;
        EXIT WHEN cur_parent IS NULL;
        cur := cur_parent;
    END LOOP;
    RETURN NEW;
END;
$$;
"""


def _cycle_precheck(bind: sa.Connection) -> None:
    exists = bind.execute(
        sa.text(
            """
            WITH RECURSIVE walk AS (
                SELECT id AS start_id, parent_id AS cur_id,
                       ARRAY[id] AS visited, false AS cycle
                FROM folders
                WHERE parent_id IS NOT NULL
                UNION ALL
                SELECT w.start_id, f.parent_id,
                       w.visited || f.id, f.id = ANY(w.visited)
                FROM walk w
                JOIN folders f ON f.id = w.cur_id
                WHERE NOT w.cycle
            )
            SELECT 1 FROM walk WHERE cycle LIMIT 1
            """
        )
    ).first()
    if exists is not None:
        raise RuntimeError("migration 0006: existing folder cycle detected; resolve first")


def upgrade() -> None:
    op.execute("LOCK TABLE files, folders, upload_sessions IN ACCESS EXCLUSIVE MODE")
    bind = op.get_bind()
    _cycle_precheck(bind)

    op.add_column("folders", sa.Column("trash_batch_id", sa.UUID(), nullable=True))
    op.add_column("folders", sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True))
    op.create_foreign_key(
        op.f("fk_folders_trash_batch_id_trash_batches"),
        "folders",
        "trash_batches",
        ["trash_batch_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    # Legacy trashed folders receive their own folder batch. The NOT EXISTS /
    # deterministic reuse also makes a downgrade -> upgrade cycle repeatable
    # without duplicating folder provenance rows.
    op.execute(
        """
        INSERT INTO trash_batches (owner_id, root_type, root_id, actor_id, created_at)
        SELECT f.owner_id, 'folder', f.id, NULL, f.trashed_at
        FROM folders f
        WHERE f.trashed_at IS NOT NULL
          AND NOT EXISTS (
              SELECT 1 FROM trash_batches b
              WHERE b.owner_id = f.owner_id
                AND b.root_type = 'folder'
                AND b.root_id = f.id
          )
        """
    )
    op.execute(
        """
        UPDATE folders f
        SET trash_batch_id = (
            SELECT b.id
            FROM trash_batches b
            WHERE b.owner_id = f.owner_id
              AND b.root_type = 'folder'
              AND b.root_id = f.id
            ORDER BY b.created_at DESC, b.id
            LIMIT 1
        )
        WHERE f.trashed_at IS NOT NULL
          AND f.trash_batch_id IS NULL
        """
    )
    missing = bind.execute(
        sa.text(
            """
            SELECT count(*) FROM folders f
            WHERE f.trashed_at IS NOT NULL
              AND (
                  f.trash_batch_id IS NULL
                  OR NOT EXISTS (
                      SELECT 1 FROM trash_batches b
                      WHERE b.id = f.trash_batch_id
                        AND b.owner_id = f.owner_id
                        AND b.root_type = 'folder'
                        AND b.root_id = f.id
                  )
              )
            """
        )
    ).scalar_one()
    if missing != 0:
        raise RuntimeError(
            f"migration 0006 invariant violation: {missing} trashed folders without batch"
        )

    op.create_check_constraint(
        op.f("ck_folders_deleted_requires_trashed"),
        "folders",
        "deleted_at IS NULL OR trashed_at IS NOT NULL",
    )
    op.create_check_constraint(
        op.f("ck_folders_trashed_requires_batch"),
        "folders",
        "trashed_at IS NULL OR trash_batch_id IS NOT NULL",
    )

    op.create_index(
        "ux_folders_active_name",
        "folders",
        ["owner_id", "parent_id", "name"],
        unique=True,
        postgresql_where=sa.text("trashed_at IS NULL AND deleted_at IS NULL"),
        postgresql_nulls_not_distinct=True,
    )
    op.drop_constraint("uq_folders_owner_parent_name", "folders", type_="unique")

    op.create_index(
        "ix_files_owner_folder_status_created",
        "files",
        [
            "owner_id",
            "folder_id",
            "status",
            sa.literal_column("created_at DESC"),
            sa.literal_column("id DESC"),
        ],
        unique=False,
    )
    op.create_index(
        "ix_folders_trash_batch",
        "folders",
        ["trash_batch_id"],
        unique=False,
        postgresql_where=sa.text("trash_batch_id IS NOT NULL"),
    )
    op.create_index(
        "ix_folders_owner_trashed",
        "folders",
        ["owner_id", "trashed_at"],
        unique=False,
        postgresql_where=sa.text("trashed_at IS NOT NULL AND deleted_at IS NULL"),
    )
    op.create_index(
        "ix_folders_owner_parent_trashed",
        "folders",
        ["owner_id", "parent_id"],
        unique=False,
        postgresql_where=sa.text("trashed_at IS NOT NULL AND deleted_at IS NULL"),
    )
    op.create_index(
        "ix_upload_sessions_folder_active",
        "upload_sessions",
        ["folder_id"],
        unique=False,
        postgresql_where=sa.text("status = 'active'"),
    )

    # Trigger defense-in-depth (architecture §8.1): locking-read ancestor walk;
    # API writers are serialized per owner by the F xact advisory lock taken
    # before any tree read/write. Direct SQL writers are still checked here;
    # concurrent direct writers may abort via deadlock/check_violation, never
    # commit a cycle.
    op.execute(_FOLDERS_NO_CYCLE_SQL)
    op.execute(
        """
        CREATE TRIGGER folders_no_cycle
        BEFORE INSERT OR UPDATE OF parent_id, owner_id ON folders
        FOR EACH ROW EXECUTE FUNCTION folders_no_cycle()
        """
    )


def downgrade() -> None:
    op.execute("LOCK TABLE files, folders, upload_sessions IN ACCESS EXCLUSIVE MODE")
    bind = op.get_bind()
    duplicate = bind.execute(
        sa.text(
            """
            SELECT 1 FROM folders
            GROUP BY owner_id, parent_id, name
            HAVING count(*) > 1
            LIMIT 1
            """
        )
    ).first()
    if duplicate is not None:
        raise RuntimeError(
            "cannot downgrade migration 0006: duplicate folder names exist under the same parent"
        )

    op.execute("DROP TRIGGER folders_no_cycle ON folders")
    op.execute("DROP FUNCTION folders_no_cycle()")
    op.drop_index("ix_upload_sessions_folder_active", table_name="upload_sessions")
    op.drop_index("ix_folders_owner_parent_trashed", table_name="folders")
    op.drop_index("ix_folders_owner_trashed", table_name="folders")
    op.drop_index("ix_folders_trash_batch", table_name="folders")
    op.drop_index("ix_files_owner_folder_status_created", table_name="files")

    op.drop_index("ux_folders_active_name", table_name="folders")
    op.create_unique_constraint(
        "uq_folders_owner_parent_name",
        "folders",
        ["owner_id", "parent_id", "name"],
        postgresql_nulls_not_distinct=True,
    )

    op.drop_constraint(op.f("ck_folders_trashed_requires_batch"), "folders", type_="check")
    op.drop_constraint(op.f("ck_folders_deleted_requires_trashed"), "folders", type_="check")
    op.drop_constraint(
        op.f("fk_folders_trash_batch_id_trash_batches"), "folders", type_="foreignkey"
    )
    op.drop_column("folders", "deleted_at")
    op.drop_column("folders", "trash_batch_id")
