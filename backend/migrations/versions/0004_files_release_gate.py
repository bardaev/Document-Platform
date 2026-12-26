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
    # Serialize DDL+backfill with any concurrent writer; the transaction is
    # committed atomically by Alembic (PostgreSQL transactional DDL).
    op.execute("LOCK TABLE files IN ACCESS EXCLUSIVE MODE")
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
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM files WHERE scan_history_verified) THEN
                RAISE EXCEPTION
                    'migration 0004: legacy files must have scan_history_verified=false';
            END IF;
        END
        $$;
        """
    )


def downgrade() -> None:
    op.drop_column("files", "scan_history_verified")
    op.drop_column("files", "infected_at")
