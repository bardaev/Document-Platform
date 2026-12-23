"""Garbage Collector: mark-and-sweep with grace period (STORAGE.md §7).

Sweep candidates: ref_count=0 AND created_at older than grace (7 days).

GC/promote synchronization protocol (shared with promote and orphan cleanup,
see app/storage/locking.py for the global lock order):
  ONE candidate per transaction. A commit releases ALL row locks of the
  transaction, so candidates are never pre-loaded in bulk: each iteration
  peeks the next candidate, takes the per-SHA advisory lock (try, non
  blocking), then re-selects the row FOR UPDATE SKIP LOCKED and re-verifies
  eligibility UNDER both locks (ref_count, live references, age). The
  physical file is removed while holding the locks, BEFORE the commit; the
  row delete + outbox/audit commit together. Promote of the same SHA takes
  the same advisory lock first (lock-or-insert upsert under it) and re-seals
  from its own source when the file is gone, so no interleaving leaves a
  ready file without its physical object. Other SHAs stay parallel
  (SKIP LOCKED + try-advisory; locked/in-flight candidates are skipped).

Crash semantics: a crash between unlink and commit rolls the transaction
back (advisory and row locks release) — the row survives with ref_count=0
(no ready file can reference it), the missing file is reported by the
integrity sweep, and any new promote of the same SHA re-seals it under the
locks. A crash after commit leaves neither row nor file; promote creates a
fresh object. Objects with live references are NEVER removed.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.audit import recorder
from app.events import outbox
from app.storage import locking, refs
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
    skipped_shas: set[str] = set()
    processed = 0
    while limit is None or processed < limit:
        peek = select(Object).where(Object.ref_count == 0, Object.created_at < cutoff)
        if skipped_shas:
            peek = peek.where(Object.sha256.not_in(skipped_shas))
        candidate = session.execute(peek.order_by(Object.sha256).limit(1)).scalar_one_or_none()
        if candidate is None:
            break
        sha = candidate.sha256
        # Advisory lock FIRST (same order as promote); skip SHAs being promoted.
        if not locking.try_lock_sha(session, sha):
            skipped_shas.add(sha)
            session.rollback()
            continue
        # Fresh row lock in THIS transaction (the previous commit released all
        # earlier locks); SKIP LOCKED avoids waiting on in-flight references.
        # populate_existing: the peek already loaded this row into the session
        # identity map — without it the re-SELECT could return the STALE
        # instance (ref_count/created_at from before the lock), defeating the
        # eligibility re-check.
        obj = session.execute(
            select(Object)
            .where(Object.id == candidate.id)
            .with_for_update(skip_locked=True)
            .execution_options(populate_existing=True)
        ).scalar_one_or_none()
        if obj is None:
            skipped_shas.add(sha)
            session.rollback()
            continue
        processed += 1
        # Eligibility re-check under advisory + row lock.
        live = refs.live_reference_count(session, obj.id)
        if obj.ref_count != 0 or live > 0 or obj.created_at >= cutoff:
            report.skipped_live += 1
            if obj.ref_count != 0 or live > 0:
                report.errors.append(f"refcount_drift:{obj.sha256[:12]}:live={live}")
            skipped_shas.add(sha)
            session.rollback()
            continue
        size = obj.size
        # Physical removal under both locks, before commit (see module doc).
        try:
            store.remove(sha)
        except Exception as exc:
            report.errors.append(f"fs_remove_failed:{sha[:12]}:{type(exc).__name__}")
            skipped_shas.add(sha)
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
