"""Per-SHA and folder-tree synchronization shared by storage paths.

Mechanism: PostgreSQL transaction-scoped advisory locks. They release
automatically on commit, rollback or disconnect (crash-safe), work BEFORE any
objects row exists (orphan case), and do not block unrelated keys.

Global lock order (identical on every path, no inversions, no deadlocks):
  1. F folder-tree advisory (two-int namespace, per owner; storage finalization)
  2. File row lock (FOR UPDATE, finalization)
  3. H pg_advisory_xact_lock(hashtext(sha256))   — per-SHA, this module
  4. objects row lock (FOR UPDATE / lock-or-insert upsert)
  5. G ObjectStore flock (metadata/locks/objects.lock) — brief FS sections

The flock is never held while acquiring an advisory lock (seal_from releases
it before the caller takes the advisory lock), so step 5 cannot invert 1–4.
"""

from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.orm import Session

# Two-int advisory namespace reserved for the Stage 5.4 folder-tree lock
# (D-048 §8.1/§17.2); never collides with one-key hashtext(sha)/quota locks.
NS_FOLDER_TREE = 0x44504654


def lock_folder_tree(session: Session, owner_id: uuid.UUID | str) -> None:
    """Take the per-owner folder-tree advisory lock for the transaction (F)."""
    session.execute(
        text("SELECT pg_advisory_xact_lock(CAST(:ns AS integer), hashtext(:owner))"),
        {"ns": NS_FOLDER_TREE, "owner": str(owner_id)},
    )


def lock_sha(session: Session, sha256: str) -> None:
    """Take the per-SHA advisory lock for the current transaction (blocking)."""
    session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:sha))"), {"sha": sha256})


def try_lock_sha(session: Session, sha256: str) -> bool:
    """Non-blocking variant: False when another transaction holds the SHA."""
    acquired = session.execute(
        text("SELECT pg_try_advisory_xact_lock(hashtext(:sha))"), {"sha": sha256}
    ).scalar_one()
    return bool(acquired)
