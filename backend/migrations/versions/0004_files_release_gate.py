"""files release gate fields

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-26 00:00:00.000000+00:00

Stage 5.4.0.1 (D-048 / D-049-O3): add the permanent release-gate markers to
files and fail-close every pre-existing row. Legacy rows cannot prove absence
of a past infected verdict because the database stores no scan history;
scan_status='clean' is not proof. Only a current confirmed infected verdict
gets an estimated infected_at from updated_at/created_at/now().

Downgrade drops both columns (the permanent markers are intentionally lost);
per UPDATE_MANAGEMENT §6.1 this requires a backup and must not be used to
resume an old application version with write privileges.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Render the runbook lock order (architecture §19.3 / UPDATE_MANAGEMENT
    # §4.1) and serialize DDL+backfill with any concurrent writer. Alembic
    # commits/rolls back the transaction atomically (PostgreSQL DDL).
    op.execute("LOCK TABLE files, folders IN ACCESS EXCLUSIVE MODE")
    bind = op.get_bind()
    files_before = bind.execute(sa.text("SELECT count(*) FROM files")).scalar_one()
    op.add_column(
        "files",
        sa.Column("infected_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.add_column(
        "files",
        sa.Column(
            "scan_history_verified",
            sa.Boolean(),
            server_default=sa.text("true"),
            nullable=False,
        ),
    )

    # Preserve any existing non-null marker; only confirmed current infected
    # verdicts get an estimated timestamp (never invent a verdict for others).
    op.execute(
        """
        UPDATE files
        SET infected_at = COALESCE(updated_at, created_at, now())
        WHERE scan_status = 'infected' AND infected_at IS NULL
        """
    )
    # Every row that existed before this migration is legacy: even clean/ready
    # rows cannot prove the absence of past infections -> permanent fail-closed.
    op.execute("UPDATE files SET scan_history_verified = false")
    files_after = bind.execute(sa.text("SELECT count(*) FROM files")).scalar_one()
    legacy_verified = bind.execute(
        sa.text("SELECT count(*) FROM files WHERE scan_history_verified")
    ).scalar_one()
    if files_after != files_before or legacy_verified != 0:
        raise RuntimeError(
            "migration 0004 invariant violation: "
            f"files {files_before}->{files_after}, legacy_verified={legacy_verified}"
        )


def downgrade() -> None:
    op.drop_column("files", "scan_history_verified")
    op.drop_column("files", "infected_at")
