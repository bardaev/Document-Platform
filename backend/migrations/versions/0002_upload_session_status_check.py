"""upload_session_status_check

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-24 00:00:00.000000+00:00

Stage 4 (D-044): enforce the documented upload_sessions status domain at the
database level so concurrent tus hooks/cleanup cannot leave an invalid state.
Existing rows already use only these statuses (stage 3 code validates them).
"""

from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_STATUSES = "('active', 'finished', 'cancelled', 'expired')"


def upgrade() -> None:
    op.create_check_constraint(
        "ck_upload_sessions_status",
        "upload_sessions",
        f"status IN {_STATUSES}",
    )


def downgrade() -> None:
    op.drop_constraint("ck_upload_sessions_status", "upload_sessions", type_="check")
