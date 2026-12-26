"""files trash_batches provenance and per-file trash batch

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-26 00:00:00.000000+00:00

Stage 5.4.2 (architecture §4.1/§4.2): add the trash batch provenance table and
link legacy trashed files to separate per-file batches. Folder trash fields
(trash_batch_id/deleted_at) are intentionally deferred to the folders
sub-stage. Release-gate markers and file statuses are not touched.

Downgrade drops the provenance table and files.trash_batch_id. Per-file trash
provenance is intentionally lost; file rows, statuses and release markers are
preserved.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("LOCK TABLE files, folders IN ACCESS EXCLUSIVE MODE")
    op.create_table(
        "trash_batches",
        sa.Column("id", sa.UUID(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("owner_id", sa.UUID(), nullable=False),
        sa.Column("root_type", sa.Text(), nullable=False),
        sa.Column("root_id", sa.UUID(), nullable=False),
        sa.Column("actor_id", sa.UUID(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "root_type IN ('file', 'folder')",
            name=op.f("ck_trash_batches_root_type"),
        ),
        sa.ForeignKeyConstraint(
            ["actor_id"],
            ["users.id"],
            name=op.f("fk_trash_batches_actor_id_users"),
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["owner_id"],
            ["users.id"],
            name=op.f("fk_trash_batches_owner_id_users"),
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_trash_batches")),
    )
    op.create_index(
        "ix_trash_batches_owner_created",
        "trash_batches",
        ["owner_id", sa.literal_column("created_at DESC")],
        unique=False,
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON trash_batches TO app_rw")
    op.execute("GRANT SELECT ON trash_batches TO app_ro, backup")

    op.add_column("files", sa.Column("trash_batch_id", sa.UUID(), nullable=True))
    op.create_foreign_key(
        op.f("fk_files_trash_batch_id_trash_batches"),
        "files",
        "trash_batches",
        ["trash_batch_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    # Legacy trash has no provenance: each pre-existing trashed file gets its
    # own batch; deleted files get no batch and remain nullable.
    op.execute(
        """
        INSERT INTO trash_batches (owner_id, root_type, root_id, actor_id, created_at)
        SELECT owner_id, 'file', id, NULL, COALESCE(trashed_at, now())
        FROM files
        WHERE status = 'trashed'
        """
    )
    op.execute(
        """
        UPDATE files f
        SET trash_batch_id = b.id
        FROM trash_batches b
        WHERE b.root_type = 'file'
          AND b.root_id = f.id
          AND f.status = 'trashed'
          AND f.trash_batch_id IS NULL
        """
    )
    bind = op.get_bind()
    trashed_count = bind.execute(
        sa.text("SELECT count(*) FROM files WHERE status = 'trashed'")
    ).scalar_one()
    unbatched = bind.execute(
        sa.text("SELECT count(*) FROM files WHERE status = 'trashed' AND trash_batch_id IS NULL")
    ).scalar_one()
    batch_count = bind.execute(sa.text("SELECT count(*) FROM trash_batches")).scalar_one()
    if unbatched != 0 or batch_count != trashed_count:
        raise RuntimeError(
            "migration 0005 invariant violation: "
            f"trashed={trashed_count}, unbatched={unbatched}, batches={batch_count}"
        )

    op.create_check_constraint(
        op.f("ck_files_trashed_requires_batch"),
        "files",
        "status <> 'trashed' OR trash_batch_id IS NOT NULL",
    )
    op.create_check_constraint(
        op.f("ck_files_trash_batch_status"),
        "files",
        "trash_batch_id IS NULL OR status IN ('trashed', 'deleted')",
    )
    op.create_index(
        "ix_files_trash_batch",
        "files",
        ["trash_batch_id"],
        unique=False,
        postgresql_where=sa.text("trash_batch_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.execute("LOCK TABLE files IN ACCESS EXCLUSIVE MODE")
    op.drop_index("ix_files_trash_batch", table_name="files")
    op.drop_constraint(op.f("ck_files_trash_batch_status"), "files", type_="check")
    op.drop_constraint(op.f("ck_files_trashed_requires_batch"), "files", type_="check")
    op.drop_constraint(op.f("fk_files_trash_batch_id_trash_batches"), "files", type_="foreignkey")
    op.drop_column("files", "trash_batch_id")
    op.drop_index("ix_trash_batches_owner_created", table_name="trash_batches")
    op.drop_table("trash_batches")
