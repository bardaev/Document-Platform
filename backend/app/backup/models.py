"""Backup catalog (DATABASE.md §3.17)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import BigInteger, DateTime, Enum, ForeignKey, Index, Text, text
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.core.db_types import PG_LSN

BackupKind = Enum("daily", "weekly", "monthly", "manual", "pre_update", name="backup_kind")
BackupStatus = Enum("running", "completed", "verified", "failed", "expired", name="backup_status")


class Backup(Base):
    __tablename__ = "backups"
    __table_args__ = (Index("ix_backups_kind", "kind", text("started_at DESC")),)

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    kind: Mapped[str] = mapped_column(BackupKind, nullable=False)
    status: Mapped[str] = mapped_column(BackupStatus, nullable=False, server_default="running")
    path: Mapped[str] = mapped_column(Text, nullable=False)
    size_bytes: Mapped[int | None] = mapped_column(BigInteger)
    manifest: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    db_lsn: Mapped[str | None] = mapped_column(PG_LSN)
    started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    created_by: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("users.id"))
