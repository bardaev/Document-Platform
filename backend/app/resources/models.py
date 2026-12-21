"""Resource tables (DATABASE.md §3.15, D-042): samples raw/hourly, budget history,
usage stats. Collection/aggregation jobs arrive at stage 20a — models only here.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    REAL,
    BigInteger,
    DateTime,
    Index,
    Integer,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.jobs.models import JobFamily


class ResourceSample(Base):
    __tablename__ = "resource_samples"
    __table_args__ = (Index("ix_samples_ts", "ts"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    cpu_pct: Mapped[float | None] = mapped_column(REAL)
    load1: Mapped[float | None] = mapped_column(REAL)
    mem_used: Mapped[int | None] = mapped_column(BigInteger)
    mem_total: Mapped[int | None] = mapped_column(BigInteger)
    swap_used: Mapped[int | None] = mapped_column(BigInteger)
    disk_used: Mapped[int | None] = mapped_column(BigInteger)
    disk_total: Mapped[int | None] = mapped_column(BigInteger)
    psi_cpu_some: Mapped[float | None] = mapped_column(REAL)
    psi_cpu_full: Mapped[float | None] = mapped_column(REAL)
    psi_mem_some: Mapped[float | None] = mapped_column(REAL)
    psi_mem_full: Mapped[float | None] = mapped_column(REAL)
    psi_io_some: Mapped[float | None] = mapped_column(REAL)
    psi_io_full: Mapped[float | None] = mapped_column(REAL)
    queue_depths: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    active_jobs: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    admission: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class ResourceSampleHourly(Base):
    """Hourly aggregates: same structure as raw samples + bucket (90-day retention)."""

    __tablename__ = "resource_samples_hourly"
    __table_args__ = (Index("ix_samples_hourly_bucket", "bucket"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    bucket: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    cpu_pct: Mapped[float | None] = mapped_column(REAL)
    load1: Mapped[float | None] = mapped_column(REAL)
    mem_used: Mapped[int | None] = mapped_column(BigInteger)
    mem_total: Mapped[int | None] = mapped_column(BigInteger)
    swap_used: Mapped[int | None] = mapped_column(BigInteger)
    disk_used: Mapped[int | None] = mapped_column(BigInteger)
    disk_total: Mapped[int | None] = mapped_column(BigInteger)
    psi_cpu_some: Mapped[float | None] = mapped_column(REAL)
    psi_cpu_full: Mapped[float | None] = mapped_column(REAL)
    psi_mem_some: Mapped[float | None] = mapped_column(REAL)
    psi_mem_full: Mapped[float | None] = mapped_column(REAL)
    psi_io_some: Mapped[float | None] = mapped_column(REAL)
    psi_io_full: Mapped[float | None] = mapped_column(REAL)
    queue_depths: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    active_jobs: Mapped[dict[str, Any]] = mapped_column(
        JSONB, nullable=False, server_default=text("'{}'::jsonb")
    )
    admission: Mapped[dict[str, Any] | None] = mapped_column(JSONB)


class ResourceBudgetHistory(Base):
    __tablename__ = "resource_budget_history"
    __table_args__ = (Index("ix_budget_history_ts", "ts"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )
    mode: Mapped[str] = mapped_column(Text, nullable=False)
    budget: Mapped[dict[str, Any]] = mapped_column(JSONB, nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(REAL)


class ResourceUsageStats(Base):
    __tablename__ = "resource_usage_stats"
    __table_args__ = (
        UniqueConstraint(
            "family", "window_start", "window_end", name="uq_usage_stats_family_window"
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    family: Mapped[str] = mapped_column(JobFamily, nullable=False)
    window_start: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    window_end: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    peak_ram_bytes: Mapped[int | None] = mapped_column(BigInteger)
    p95_ram_bytes: Mapped[int | None] = mapped_column(BigInteger)
    cpu_time_ms: Mapped[int | None] = mapped_column(BigInteger)
    io_bytes: Mapped[int | None] = mapped_column(BigInteger)
    duration_p95_ms: Mapped[int | None] = mapped_column(Integer)
    oom_count: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    admission_reject_reasons: Mapped[dict[str, Any] | None] = mapped_column(JSONB)
