"""Per-SHA synchronization shared by GC, promote and orphan cleanup.

Mechanism: PostgreSQL transaction-scoped advisory locks keyed by
hashtext(sha256). They release automatically on commit, rollback or
disconnect (crash-safe), work BEFORE any objects row exists (orphan case),
and do not block operations on other SHAs (hashtext collisions only cause
rare extra serialization of unrelated SHAs, never incorrectness).

Global lock order (identical on every path, no inversions, no deadlocks):
  1. pg_advisory_xact_lock(hashtext(sha256))   — per-SHA, this module
  2. objects row lock (FOR UPDATE / lock-or-insert upsert)
  3. ObjectStore flock (metadata/locks/objects.lock) — brief FS sections

The flock is never held while acquiring an advisory lock (seal_from releases
it before the caller takes the advisory lock), so step 3 cannot invert 1/2.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.orm import Session


def lock_sha(session: Session, sha256: str) -> None:
    """Take the per-SHA advisory lock for the current transaction (blocking)."""
    session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:sha))"), {"sha": sha256})


def try_lock_sha(session: Session, sha256: str) -> bool:
    """Non-blocking variant: False when another transaction holds the SHA."""
    acquired = session.execute(
        text("SELECT pg_try_advisory_xact_lock(hashtext(:sha))"), {"sha": sha256}
    ).scalar_one()
    return bool(acquired)
