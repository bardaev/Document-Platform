"""Garbage Collector: mark-and-sweep with grace period (STORAGE.md §7).

Sweep candidates: ref_count=0 AND created_at older than grace (7 days).
Row locks (FOR UPDATE SKIP LOCKED) serialize against incref/decref: a new
reference committed before our lock is seen as live and the object is kept.
Deletion order: DB row first (committed), then physical file — a crash in
between leaves a harmless orphan file picked up by the integrity sweep.
Objects with live references are NEVER removed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import recorder
from app.events import outbox
from app.storage import refs
from app.storage.models import Object
from app.storage.objects import ObjectStore
from app.storage.results import GcReport


def gc_collect(
    session: Session,
    store: ObjectStore,
    *,
    grace_days: int = 7,
    now: datetime | None = None,
    limit: int | None = None,
) -> GcReport:
    report = GcReport()
    cutoff = (now or datetime.now(UTC)) - timedelta(days=grace_days)
    stmt = (
        select(Object)
        .where(Object.ref_count == 0, Object.created_at < cutoff)
        .with_for_update(skip_locked=True)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    candidates = session.execute(stmt).scalars().all()
    for obj in candidates:
        live = refs.live_reference_count(session, obj.id)
        if live > 0:
            report.skipped_live += 1
            report.errors.append(f"refcount_drift:{obj.sha256[:12]}:live={live}")
            session.rollback()
            continue
        sha, size = obj.sha256, obj.size
        session.delete(obj)
        outbox.emit(
            session,
            type="system.maintenance",
            aggregate_type="system",
            payload={"action": "gc.object_removed", "sha256": sha, "size": size},
        )
        recorder.record(
            session,
            actor_type="system",
            action="gc.object_removed",
            target_type="object",
            payload={"sha256": sha, "size": size},
        )
        session.commit()
        try:
            store.remove(sha)
        except Exception as exc:  # orphan file is safe; next sweep handles it
            report.errors.append(f"fs_remove_failed:{sha[:12]}:{type(exc).__name__}")
        report.objects_removed += 1
        report.bytes_reclaimed += size
    session.commit()
    return report
