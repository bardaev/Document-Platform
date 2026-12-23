"""Garbage Collector: mark-and-sweep with grace period (STORAGE.md §7).

Sweep candidates: ref_count=0 AND created_at older than grace (7 days).

GC/promote synchronization protocol (single lock order, per SHA):
  1. Lock the candidate row (FOR UPDATE SKIP LOCKED) — never blocks promotes
     of other SHAs; a row locked by an in-flight promote is skipped.
  2. Re-verify eligibility UNDER the lock (ref_count, live references, age).
  3. Remove the physical file WHILE STILL HOLDING the row lock, BEFORE the
     commit. Promote of the same SHA serializes on the same row lock (its
     lock-or-insert upsert waits here) and afterwards re-checks existence
     under the lock, re-sealing from its own source when the file is gone.
  4. Delete the row + outbox/audit and commit.

Crash semantics: a crash between unlink and commit rolls the transaction
back — the row survives with ref_count=0 (no ready file can reference it),
the missing file is reported by the integrity sweep, and any new promote of
the same SHA re-seals it under the row lock. A crash after commit leaves
neither row nor file; promote creates a fresh object. No interleaving leaves
a ready file pointing at a missing object. Objects with live references are
NEVER removed.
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
        # Eligibility re-check under the row lock: a reference or age change
        # committed before we acquired the lock must keep the object alive.
        live = refs.live_reference_count(session, obj.id)
        if obj.ref_count != 0 or live > 0 or obj.created_at >= cutoff:
            report.skipped_live += 1
            if obj.ref_count != 0 or live > 0:
                report.errors.append(f"refcount_drift:{obj.sha256[:12]}:live={live}")
            session.rollback()
            continue
        sha, size = obj.sha256, obj.size
        # Physical removal under the row lock, before commit (see module doc).
        try:
            store.remove(sha)
        except Exception as exc:
            report.errors.append(f"fs_remove_failed:{sha[:12]}:{type(exc).__name__}")
            session.rollback()
            continue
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
        report.objects_removed += 1
        report.bytes_reclaimed += size
    session.commit()
    return report
