"""File Manager tables: folders, files, upload_sessions (DATABASE.md §3.4, §3.6–3.7)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Text,
    text,
)
from sqlalchemy.dialects.postgresql import CHAR, JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base

FileStatus = Enum("staged", "quarantined", "ready", "trashed", "deleted", name="file_status")
ScanStatus = Enum(
    "pending",
    "scanning",
    "clean",
    "infected",
    "suspicious",
    "skipped",
    "error",
    name="scan_status",
)


class Folder(Base):
    __tablename__ = "folders"
    __table_args__ = (
        CheckConstraint("length(name) BETWEEN 1 AND 255", name="name_length"),
        CheckConstraint(
            "deleted_at IS NULL OR trashed_at IS NOT NULL",
            name="deleted_requires_trashed",
        ),
        CheckConstraint(
            "trashed_at IS NULL OR trash_batch_id IS NOT NULL",
            name="trashed_requires_batch",
        ),
        # Active-folder namespace only; trashed/deleted names are not reserved.
        # NULLS NOT DISTINCT (PG15+) covers root folders (parent_id IS NULL).
        Index(
            "ux_folders_active_name",
            "owner_id",
            "parent_id",
            "name",
            unique=True,
            postgresql_where=text("trashed_at IS NULL AND deleted_at IS NULL"),
            postgresql_nulls_not_distinct=True,
        ),
        Index(
            "ix_folders_trash_batch",
            "trash_batch_id",
            postgresql_where=text("trash_batch_id IS NOT NULL"),
        ),
        Index(
            "ix_folders_owner_trashed",
            "owner_id",
            "trashed_at",
            postgresql_where=text("trashed_at IS NOT NULL AND deleted_at IS NULL"),
        ),
        Index(
            "ix_folders_owner_parent_trashed",
            "owner_id",
            "parent_id",
            postgresql_where=text("trashed_at IS NOT NULL AND deleted_at IS NULL"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    parent_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("folders.id", ondelete="RESTRICT")
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    trashed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    trash_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("trash_batches.id", ondelete="RESTRICT")
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class TrashBatch(Base):
    __tablename__ = "trash_batches"
    __table_args__ = (
        CheckConstraint("root_type IN ('file', 'folder')", name="root_type"),
        Index("ix_trash_batches_owner_created", "owner_id", text("created_at DESC")),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    root_type: Mapped[str] = mapped_column(Text, nullable=False)
    root_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False)
    actor_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class File(Base):
    __tablename__ = "files"
    __table_args__ = (
        CheckConstraint("length(name) BETWEEN 1 AND 255", name="name_length"),
        Index("ix_files_owner_status", "owner_id", "status", text("created_at DESC")),
        Index("ix_files_folder", "folder_id", postgresql_where=text("status = 'ready'")),
        Index("ix_files_sha", "sha256"),
        Index("ix_files_trashed", "trashed_at", postgresql_where=text("status = 'trashed'")),
        # Unique among ready files only; NULLS NOT DISTINCT so the root folder
        # (folder_id IS NULL) also enforces name uniqueness (PG15+, see DATABASE.md §3.6).
        Index(
            "ux_files_ready_name",
            "owner_id",
            "folder_id",
            "name",
            unique=True,
            postgresql_where=text("status = 'ready'"),
            postgresql_nulls_not_distinct=True,
        ),
        CheckConstraint(
            "status <> 'trashed' OR trash_batch_id IS NOT NULL",
            name="trashed_requires_batch",
        ),
        CheckConstraint(
            "trash_batch_id IS NULL OR status IN ('trashed', 'deleted')",
            name="trash_batch_status",
        ),
        Index(
            "ix_files_trash_batch",
            "trash_batch_id",
            postgresql_where=text("trash_batch_id IS NOT NULL"),
        ),
        Index(
            "ix_files_owner_folder_status_created",
            "owner_id",
            "folder_id",
            "status",
            text("created_at DESC"),
            text("id DESC"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    owner_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="RESTRICT"), nullable=False
    )
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("folders.id", ondelete="RESTRICT")
    )
    trash_batch_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("trash_batches.id", ondelete="RESTRICT")
    )
    object_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("objects.id", ondelete="RESTRICT")
    )
    name: Mapped[str] = mapped_column(Text, nullable=False)
    size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    sha256: Mapped[str] = mapped_column(CHAR(64), nullable=False)
    mime_type: Mapped[str] = mapped_column(Text, nullable=False)
    declared_ext: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(FileStatus, nullable=False, server_default="staged")
    scan_status: Mapped[str] = mapped_column(ScanStatus, nullable=False, server_default="pending")
    scan_report: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
    infected_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    scan_history_verified: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    source: Mapped[str] = mapped_column(Text, nullable=False, server_default="upload")
    # Cyclic FK files -> jobs (jobs links back via job_inputs/job_outputs):
    # created via ALTER TABLE after both tables exist (use_alter).
    origin_job_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("jobs.id", use_alter=True, name="fk_files_origin_job_id"),
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    trashed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class UploadSession(Base):
    __tablename__ = "upload_sessions"
    __table_args__ = (
        Index("ix_upload_active", "status", "expires_at"),
        Index(
            "ix_upload_sessions_folder_active",
            "folder_id",
            postgresql_where=text("status = 'active'"),
        ),
        CheckConstraint(
            "status IN ('active', 'finished', 'cancelled', 'expired')",
            name="ck_upload_sessions_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), primary_key=True, server_default=text("gen_random_uuid()")
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    file_name: Mapped[str] = mapped_column(Text, nullable=False)
    declared_size: Mapped[int | None] = mapped_column(BigInteger)
    offset: Mapped[int] = mapped_column(BigInteger, nullable=False, server_default=text("0"))
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="active")
    folder_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("folders.id")
    )
    sha256: Mapped[str | None] = mapped_column(CHAR(64))
    file_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), ForeignKey("files.id"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
