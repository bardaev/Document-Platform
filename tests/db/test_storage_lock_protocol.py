"""Deterministic lock-protocol regressions on real PG17 (second audit round).

1. GC: a commit releases ALL row locks of the transaction — the second
   candidate must be processed under a FRESH lock, never under the locks
   taken before the first commit.
2. Integrity orphan cleanup: the whole recheck->remove interval must be
   covered by the same per-SHA advisory lock promote uses.

Barriers/events force the exact interleavings; a plain parallel run would
not prove either window.
"""

from __future__ import annotations

import os
import threading
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from app.storage.hashing import stream_sha256_file

from .test_storage_promote import _png_bytes, _stage


def _aged_zero_ref_object(sm: object, rw: psycopg.Connection, payload: bytes) -> tuple[str, int]:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    sha, size = stream_sha256_file(_stage(manager, payload))
    manager.store.seal_from(_stage(manager, payload), sha, size)
    rw.execute(
        "INSERT INTO objects (sha256, size, storage_path, ref_count) VALUES (%s, %s, %s, 0)",
        (sha, size, f"objects/{sha[:2]}/{sha[2:4]}/{sha}"),
    )
    rw.execute(
        "UPDATE objects SET created_at = now() - interval '8 days' WHERE sha256 = %s", (sha,)
    )
    return sha, size


def test_gc_second_candidate_locked_after_first_commit(
    sm: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.storage import refs
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload_a = _png_bytes(31, 31)
    payload_b = _png_bytes(32, 32)
    sha_a, size_a = _aged_zero_ref_object(manager, rw, payload_a)
    sha_b, size_b = _aged_zero_ref_object(manager, rw, payload_b)
    # GC iterates ordered by sha256: force a known first/second candidate.
    first_sha, second_sha = sorted([sha_a, sha_b])
    second_payload = payload_a if second_sha == sha_a else payload_b
    second_size = size_a if second_sha == sha_a else size_b
    second_id = rw.execute("SELECT id FROM objects WHERE sha256 = %s", (second_sha,)).fetchone()[0]

    first_removed = threading.Event()
    release_first = threading.Event()
    gc_at_second = threading.Event()
    release_second = threading.Event()
    real_remove = manager.store.remove
    real_live = refs.live_reference_count

    def gated_remove(target_sha: str) -> bool:
        if target_sha == first_sha:
            removed = real_remove(target_sha)
            first_removed.set()
            if not release_first.wait(timeout=30):
                raise RuntimeError("release_first timeout")
            return removed
        return real_remove(target_sha)

    def gated_live(session: object, object_id: uuid.UUID) -> int:
        if str(object_id) == str(second_id) and not gc_at_second.is_set():
            gc_at_second.set()
            if not release_second.wait(timeout=30):
                raise RuntimeError("release_second timeout")
        return real_live(session, object_id)  # type: ignore[arg-type]

    monkeypatch.setattr(manager.store, "remove", gated_remove)
    monkeypatch.setattr(refs, "live_reference_count", gated_live)

    gc_reports: list[object] = []
    gc_errors: list[Exception] = []

    def gc_worker() -> None:
        try:
            gc_reports.append(manager.gc())
        except Exception as exc:  # noqa: BLE001
            gc_errors.append(exc)

    t_gc = threading.Thread(target=gc_worker)
    t_gc.start()
    assert first_removed.wait(timeout=30), "GC never removed the first candidate"
    release_first.set()  # GC commits candidate 1 -> ALL its row locks release
    assert gc_at_second.wait(timeout=30), "GC never reached the second candidate"

    # Commit 1 happened: the first row is gone. Under the OLD protocol the
    # second candidate's lock was released here; under the new one GC holds a
    # FRESH advisory+row lock, so a promote of the second SHA must block.
    assert (
        rw.execute("SELECT count(*) FROM objects WHERE sha256 = %s", (first_sha,)).fetchone()[0]
        == 0
    )
    promote_results: list[object] = []
    promote_errors: list[Exception] = []

    def promote_worker() -> None:
        try:
            with manager.session_factory() as session:
                result = manager.promote(
                    session,
                    source=_stage(manager, second_payload),
                    owner_id=uuid.UUID(user_id),
                    name="second.png",
                )
            promote_results.append(result)
        except Exception as exc:  # noqa: BLE001
            promote_errors.append(exc)

    t_pr = threading.Thread(target=promote_worker)
    t_pr.start()
    t_pr.join(timeout=2)
    assert t_pr.is_alive(), (
        "promote of the second SHA completed while GC held its lock — the "
        f"post-commit lock was lost: errors={promote_errors} results={promote_results}"
    )

    release_second.set()
    t_gc.join(timeout=30)
    t_pr.join(timeout=30)
    assert not t_gc.is_alive() and not t_pr.is_alive(), "worker threads hung (deadlock?)"
    assert not gc_errors, gc_errors
    assert not promote_errors, promote_errors
    assert gc_reports[0].objects_removed == 2  # type: ignore[attr-defined]

    # GC removed the second object (no live reference at re-check time), then
    # promote re-sealed it under the lock: ready file WITH physical object.
    assert manager.store.exists(second_sha)
    assert manager.store.verify(second_sha, second_size) == (second_sha, second_size)
    assert (
        rw.execute("SELECT count(*) FROM objects WHERE sha256 = %s", (second_sha,)).fetchone()[0]
        == 1
    )
    assert (
        rw.execute("SELECT ref_count FROM objects WHERE sha256 = %s", (second_sha,)).fetchone()[0]
        == 1
    )
    result = promote_results[0]
    row = rw.execute(
        "SELECT status, object_id FROM files WHERE id = %s",
        (str(result.file_id),),  # type: ignore[attr-defined]
    ).fetchone()
    assert row[0] == "ready" and row[1] is not None
    assert not manager.store.exists(first_sha)


def test_orphan_cleanup_window_synced_with_promote(
    sm: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(33, 33)
    sha, size = stream_sha256_file(_stage(manager, payload))
    manager.store.seal_from(_stage(manager, payload), sha, size)  # no DB row
    old = (datetime.now(UTC) - timedelta(days=8)).timestamp()
    os.utime(manager.store.object_path(sha), (old, old))

    at_removal = threading.Event()
    release_removal = threading.Event()
    real_remove = manager.store.remove

    def gated_remove(target_sha: str) -> bool:
        if target_sha == sha:
            # Past the row re-check, immediately BEFORE physical removal:
            # the advisory lock must already be held here.
            at_removal.set()
            if not release_removal.wait(timeout=30):
                raise RuntimeError("release_removal timeout")
        return real_remove(target_sha)

    monkeypatch.setattr(manager.store, "remove", gated_remove)

    sweep_reports: list[object] = []
    sweep_errors: list[Exception] = []

    def sweep_worker() -> None:
        try:
            sweep_reports.append(manager.integrity_sweep(fix_safe_orphans=True))
        except Exception as exc:  # noqa: BLE001
            sweep_errors.append(exc)

    t_sw = threading.Thread(target=sweep_worker)
    t_sw.start()
    assert at_removal.wait(timeout=30), "sweep never reached the orphan removal point"

    promote_results: list[object] = []
    promote_errors: list[Exception] = []

    def promote_worker() -> None:
        try:
            with manager.session_factory() as session:
                result = manager.promote(
                    session,
                    source=_stage(manager, payload),
                    owner_id=uuid.UUID(user_id),
                    name="orphan-race.png",
                )
            promote_results.append(result)
        except Exception as exc:  # noqa: BLE001
            promote_errors.append(exc)

    t_pr = threading.Thread(target=promote_worker)
    t_pr.start()
    t_pr.join(timeout=2)
    assert t_pr.is_alive(), (
        "promote completed inside the sweep's recheck->remove window — the "
        f"interval is not lock-protected: errors={promote_errors} results={promote_results}"
    )

    release_removal.set()
    t_sw.join(timeout=30)
    t_pr.join(timeout=30)
    assert not t_sw.is_alive() and not t_pr.is_alive(), "worker threads hung (deadlock?)"
    assert not sweep_errors, sweep_errors
    assert not promote_errors, promote_errors
    assert sweep_reports[0].orphans_removed == 1  # type: ignore[attr-defined]

    # Sweep removed the then-orphan file; promote (waiting on the same
    # advisory lock) re-sealed it afterwards: ready file WITH physical object.
    assert manager.store.exists(sha)
    assert manager.store.verify(sha, size) == (sha, size)
    assert rw.execute("SELECT count(*) FROM objects WHERE sha256 = %s", (sha,)).fetchone()[0] == 1
    assert rw.execute("SELECT ref_count FROM objects WHERE sha256 = %s", (sha,)).fetchone()[0] == 1
    result = promote_results[0]
    row = rw.execute(
        "SELECT status, object_id FROM files WHERE id = %s",
        (str(result.file_id),),  # type: ignore[attr-defined]
    ).fetchone()
    assert row[0] == "ready" and row[1] is not None


def test_parallel_different_sha_promotes_and_gc_no_deadlock(
    sm: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    stale_sha, _ = _aged_zero_ref_object(manager, rw, _png_bytes(34, 34))
    payloads = [_png_bytes(35, 35), _png_bytes(36, 36)]
    errors: list[Exception] = []
    results: list[object] = []
    lock = threading.Lock()

    def promote_worker(payload: bytes) -> None:
        try:
            with manager.session_factory() as session:
                result = manager.promote(
                    session,
                    source=_stage(manager, payload),
                    owner_id=uuid.UUID(user_id),
                    name=f"par-{uuid.uuid4()}.png",
                )
            with lock:
                results.append(result)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    def gc_worker() -> None:
        try:
            manager.gc()
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=promote_worker, args=(p,)) for p in payloads]
    threads.append(threading.Thread(target=gc_worker))
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "deadlock: threads hung"
    assert not errors, errors
    assert len(results) == 2
    for result in results:
        assert manager.store.exists(result.sha256)  # type: ignore[attr-defined]
        row = rw.execute(
            "SELECT status FROM files WHERE id = %s",
            (str(result.file_id),),  # type: ignore[attr-defined]
        ).fetchone()
        assert row[0] == "ready"
    assert not manager.store.exists(stale_sha)  # unrelated stale object collected
    assert (
        rw.execute("SELECT count(*) FROM objects WHERE sha256 = %s", (stale_sha,)).fetchone()[0]
        == 0
    )


def _gc_with_mutation_before_advisory(
    sm: object,
    rw: psycopg.Connection,
    monkeypatch: pytest.MonkeyPatch,
    sha: str,
    mutate: object,
) -> object:
    """Run GC; between its peek and advisory-lock acquisition, commit a change.

    The barrier sits INSIDE the GC session's try_lock_sha call, i.e. after the
    peek loaded the row into this same Session's identity map. The mutation is
    committed by another connection before GC takes the lock, so the locked
    re-SELECT must refresh the ORM instance (populate_existing) to see it.
    """
    from app.storage import locking
    from app.storage.models import Object
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    peek_done = threading.Event()
    proceed = threading.Event()
    real_try = locking.try_lock_sha

    def gated_try(session: object, target_sha: str) -> bool:
        if target_sha == sha and not peek_done.is_set():
            # Prove the row is ALREADY loaded in this GC session's identity map
            # (the peek), so a non-refreshing re-SELECT would return stale data.
            loaded = [
                obj
                for obj in session.identity_map.values()  # type: ignore[attr-defined]
                if isinstance(obj, Object) and obj.sha256 == sha
            ]
            assert loaded, "GC session must have the peeked row in its identity map"
            peek_done.set()
            if not proceed.wait(timeout=30):
                raise RuntimeError("mutation barrier timeout")
        return real_try(session, target_sha)  # type: ignore[arg-type]

    monkeypatch.setattr(locking, "try_lock_sha", gated_try)

    reports: list[object] = []
    errors: list[Exception] = []

    def gc_worker() -> None:
        try:
            reports.append(manager.gc())
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t_gc = threading.Thread(target=gc_worker)
    t_gc.start()
    assert peek_done.wait(timeout=30), f"GC never reached the advisory-lock step: errors={errors}"
    mutate(rw)  # type: ignore[operator]  # committed on another connection
    proceed.set()
    t_gc.join(timeout=30)
    assert not t_gc.is_alive(), "GC thread hung"
    assert not errors, errors
    return reports[0]


def test_gc_reselect_refreshes_stale_refcount_from_identity_map(
    sm: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(41, 41)
    sha, _size = _aged_zero_ref_object(manager, rw, payload)

    def bump_refcount(conn: psycopg.Connection) -> None:
        # ref_count drift WITHOUT a files row: live_reference_count stays 0,
        # so only a REFRESHED ref_count can keep the object alive.
        conn.execute("UPDATE objects SET ref_count = 1 WHERE sha256 = %s", (sha,))

    report = _gc_with_mutation_before_advisory(manager, rw, monkeypatch, sha, bump_refcount)
    assert report.objects_removed == 0  # type: ignore[attr-defined]
    assert report.skipped_live == 1  # type: ignore[attr-defined]
    assert any("refcount_drift" in e for e in report.errors)  # type: ignore[attr-defined]
    assert manager.store.exists(sha)
    assert rw.execute("SELECT count(*) FROM objects WHERE sha256 = %s", (sha,)).fetchone()[0] == 1


def test_gc_reselect_refreshes_stale_created_at_from_identity_map(
    sm: object,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(42, 42)
    sha, _size = _aged_zero_ref_object(manager, rw, payload)

    def rejuvenate(conn: psycopg.Connection) -> None:
        # Age change only: ref_count/live stay 0, so only a REFRESHED
        # created_at can keep the object inside the grace period.
        conn.execute("UPDATE objects SET created_at = now() WHERE sha256 = %s", (sha,))

    report = _gc_with_mutation_before_advisory(manager, rw, monkeypatch, sha, rejuvenate)
    assert report.objects_removed == 0  # type: ignore[attr-defined]
    assert report.skipped_live == 1  # type: ignore[attr-defined]
    assert not report.errors  # type: ignore[attr-defined]  # age skip, no drift
    assert manager.store.exists(sha)
    assert rw.execute("SELECT count(*) FROM objects WHERE sha256 = %s", (sha,)).fetchone()[0] == 1
