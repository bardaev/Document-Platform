"""Integrity sweep: FS <-> PostgreSQL verification (STORAGE.md §7/§9).

Streaming SHA256 per object; verified_at is set ONLY after a successful check.
Discrepancies in user data are reported, never auto-deleted. The only safe
auto-fix: orphan object files (content-addressed path, no DB row) older than
the GC grace period — proven unused by age + absence of any row.

`sample` limits ONLY the integrity verification pass. Orphan detection always
uses the FULL set of DB sha256 values: an object absent from a sample is NOT
an orphan. Before removal the absence of a row is re-checked (a promote may
have committed a referencing row while the sweep was running).
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.storage import locking, refs
from app.storage.hashing import stream_sha256_file
from app.storage.models import Object
from app.storage.objects import ObjectStore
from app.storage.paths import object_relpath
from app.storage.results import IntegrityReport

_SHA_RE = re.compile(r"^[0-9a-f]{64}$")


def integrity_sweep(
    session: Session,
    store: ObjectStore,
    *,
    sample: int | None = None,
    fix_safe_orphans: bool = False,
    grace_days: int = 7,
    now: datetime | None = None,
) -> IntegrityReport:
    report = IntegrityReport()
    current = now or datetime.now(UTC)
    # Orphan safety: the complete sha set, independent of any sampling.
    all_shas: set[str] = set(session.execute(select(Object.sha256)).scalars().all())
    stmt = select(Object)
    if sample is not None:
        stmt = stmt.limit(sample)
    rows = session.execute(stmt).scalars().all()
    for obj in rows:
        report.checked += 1
        if obj.storage_path != object_relpath(obj.sha256):
            report.bad_paths.append(obj.sha256)
            continue
        path = store.object_path(obj.sha256)
        if not path.is_file():
            report.missing_files.append(obj.sha256)
            continue
        try:
            actual_sha, actual_size = stream_sha256_file(path)
        except OSError as exc:
            report.errors.append(f"unreadable:{obj.sha256[:12]}:{type(exc).__name__}")
            continue
        if actual_sha != obj.sha256:
            report.sha_mismatches.append(obj.sha256)
            continue
        if actual_size != obj.size:
            report.size_mismatches.append(obj.sha256)
            continue
        live = refs.live_reference_count(session, obj.id)
        if live != obj.ref_count:
            report.refcount_drift.append(f"{obj.sha256[:12]}:db={obj.ref_count}:live={live}")
        obj.verified_at = current
        report.ok += 1
    session.commit()

    cutoff = current - timedelta(days=grace_days)
    for path in store.walk_object_files():
        sha = path.name
        if not _SHA_RE.match(sha) or sha in all_shas:
            continue
        report.orphan_files.append(sha)
        if fix_safe_orphans:
            mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=UTC)
            if mtime < cutoff:
                # Same per-SHA advisory lock as promote/GC (locking.py): it
                # covers the WHOLE check->remove interval and works while no
                # objects row exists yet. A promote of this SHA either commits
                # its row before we acquire the lock (re-check sees it) or
                # waits and re-seals the file afterwards under its own lock.
                locking.lock_sha(session, sha)
                row_present = session.execute(
                    select(Object.id).where(Object.sha256 == sha).limit(1)
                ).first()
                if row_present is None:
                    try:
                        store.remove(sha)
                        report.orphans_removed += 1
                    except Exception as exc:
                        report.errors.append(
                            f"orphan_remove_failed:{sha[:12]}:{type(exc).__name__}"
                        )
                session.commit()  # releases the advisory lock per orphan
    return report
