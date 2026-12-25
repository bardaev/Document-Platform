"""user_quotas

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-24 00:00:00.000000+00:00

Stage 5.3 (D-047 approval): per-user quota overrides, 1:1 with users.
Only the existing quota kind is stored (storage bytes, int >= 0); absence of
a row or NULL means inherit the global settings `quota.user_bytes`. No data
backfill: all existing users keep inheriting system defaults.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "user_quotas",
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("user_bytes", sa.BigInteger(), nullable=True),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "user_bytes IS NULL OR user_bytes >= 0",
            name=op.f("ck_user_quotas_user_bytes_nonnegative"),
        ),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name=op.f("fk_user_quotas_user_id_users"), ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("user_id", name=op.f("pk_user_quotas")),
    )
    op.execute("GRANT SELECT, INSERT, UPDATE, DELETE ON user_quotas TO app_rw")
    op.execute("GRANT SELECT ON user_quotas TO app_ro, backup")


def downgrade() -> None:
    op.drop_table("user_quotas")
