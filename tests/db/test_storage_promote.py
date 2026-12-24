"""Promote / dedup / concurrency on real PostgreSQL 17 (compose test profile)."""

from __future__ import annotations

import hashlib
import threading
import uuid
from pathlib import Path

import psycopg
import pytest

from app.storage.errors import StorageConflict


def _png_bytes(width: int = 8, height: int = 8) -> bytes:
    import struct
    import zlib

    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    raw = b"".join(b"\x00" + b"\x10\x20\x30" * width for _ in range(height))
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def _stage(sm: object, payload: bytes) -> Path:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    manager.staging_uploads.mkdir(parents=True, exist_ok=True)
    path = manager.staging_uploads / str(uuid.uuid4())
    path.write_bytes(payload)
    return path


def test_promote_ready_with_event_and_refcount(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes()
    source = _stage(manager, payload)
    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=source,
            owner_id=uuid.UUID(user_id),
            name="photo.png",
            declared_ext="png",
        )
    assert result.scan_status == "skipped"  # off mode in tests; structural checks ran
    assert not result.quarantined
    row = rw.execute(
        "SELECT status, scan_status, object_id FROM files WHERE id = %s", (str(result.file_id),)
    ).fetchone()
    assert row is not None and row[0] == "ready"
    obj = rw.execute(
        "SELECT ref_count, sha256, size FROM objects WHERE id = %s", (str(result.object_id),)
    ).fetchone()
    assert obj is not None
    assert obj[0] == 1
    assert obj[1] == hashlib.sha256(payload).hexdigest()
    assert obj[2] == len(payload)
    event = rw.execute(
        "SELECT type, published_at FROM events WHERE aggregate_id = %s ORDER BY seq DESC LIMIT 1",
        (str(result.file_id),),
    ).fetchone()
    assert event is not None and event[0] == "file.ready" and event[1] is None
    assert manager.store.exists(obj[1])
    assert not source.exists()


def test_dedup_different_owners_single_object(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    other = rw.execute(
        "INSERT INTO users (username, password_hash) VALUES ('other-owner', 'x') RETURNING id"
    ).fetchone()[0]
    payload = _png_bytes(16, 16)
    with manager.session_factory() as session:
        first = manager.promote(
            session, source=_stage(manager, payload), owner_id=uuid.UUID(user_id), name="a.png"
        )
        second = manager.promote(
            session, source=_stage(manager, payload), owner_id=other, name="b.png"
        )
    assert first.object_id == second.object_id
    assert second.deduplicated
    count = rw.execute(
        "SELECT ref_count FROM objects WHERE id = %s", (str(first.object_id),)
    ).fetchone()[0]
    assert count == 2
    files = rw.execute("SELECT count(*) FROM files").fetchone()[0]
    assert files == 2


def test_concurrent_promote_same_sha(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(32, 32)
    sha = hashlib.sha256(payload).hexdigest()
    sources = [_stage(manager, payload) for _ in range(6)]
    errors: list[Exception] = []
    results: list[uuid.UUID] = []
    lock = threading.Lock()

    def worker(src: Path) -> None:
        try:
            with manager.session_factory() as session:
                result = manager.promote(
                    session, source=src, owner_id=uuid.UUID(user_id), name=f"p-{uuid.uuid4()}.png"
                )
            with lock:
                results.append(result.object_id)
        except Exception as exc:  # noqa: BLE001
            with lock:
                errors.append(exc)

    threads = [threading.Thread(target=worker, args=(src,)) for src in sources]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors, errors
    assert len(set(results)) == 1
    obj = rw.execute("SELECT ref_count FROM objects WHERE sha256 = %s", (sha,)).fetchone()
    assert obj is not None and obj[0] == 6
    physical = list((manager.root / "objects" / sha[:2] / sha[2:4]).glob(sha))
    assert len(physical) == 1


def test_declared_size_mismatch_rejected(sm: object, user_id: str, clamav_mode: object) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    source = _stage(manager, _png_bytes())
    with manager.session_factory() as session, pytest.raises(StorageConflict):
        manager.promote(
            session,
            source=source,
            owner_id=uuid.UUID(user_id),
            name="x.png",
            declared_size=10_000_000,
        )


def test_required_mode_without_clamd_fail_closed(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    clamav_mode("required")  # type: ignore[operator]
    source = _stage(manager, _png_bytes())
    with manager.session_factory() as session:
        result = manager.promote(session, source=source, owner_id=uuid.UUID(user_id), name="fc.png")
    assert result.quarantined
    assert result.scan_status == "error"
    row = rw.execute(
        "SELECT status, object_id FROM files WHERE id = %s", (str(result.file_id),)
    ).fetchone()
    assert row is not None and row[0] == "quarantined" and row[1] is None
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 0


def test_zip_slip_stays_quarantined_with_audit(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    import zipfile

    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    source = manager.staging_uploads / str(uuid.uuid4())
    with zipfile.ZipFile(source, "w") as archive:
        archive.writestr("../../evil.txt", b"pwned")
    with manager.session_factory() as session:
        result = manager.promote(
            session, source=source, owner_id=uuid.UUID(user_id), name="evil.zip"
        )
    assert result.quarantined
    assert result.scan_status == "suspicious"
    audit = rw.execute(
        "SELECT action FROM audit_log WHERE target_id = %s", (str(result.file_id),)
    ).fetchone()
    assert audit is not None and audit[0] == "scan.blocked"
    sha = hashlib.sha256(source.read_bytes()).hexdigest() if source.exists() else None
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 0
    assert sha is None or not manager.store.exists(sha)


def test_idempotent_repeat_via_upload_session(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    session_id = uuid.uuid4()
    rw.execute(
        "INSERT INTO upload_sessions (id, user_id, file_name, status, expires_at) "
        "VALUES (%s, %s, 'r.png', 'active', now() + interval '1 day')",
        (str(session_id), user_id),
    )
    payload = _png_bytes(4, 4)
    with manager.session_factory() as session:
        first = manager.promote(
            session,
            source=_stage(manager, payload),
            owner_id=uuid.UUID(user_id),
            name="r.png",
            upload_session_id=session_id,
        )
        second = manager.promote(
            session,
            source=_stage(manager, payload),
            owner_id=uuid.UUID(user_id),
            name="r.png",
            upload_session_id=session_id,
        )
    assert first.file_id == second.file_id
    assert (
        rw.execute(
            "SELECT ref_count FROM objects WHERE id = %s", (str(first.object_id),)
        ).fetchone()[0]
        == 1
    )
    status = rw.execute(
        "SELECT status FROM upload_sessions WHERE id = %s", (str(session_id),)
    ).fetchone()[0]
    assert status == "finished"


def test_rollback_restores_refcount(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage import refs
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=_stage(manager, _png_bytes(2, 2)),
            owner_id=uuid.UUID(user_id),
            name="rb.png",
        )
    with manager.session_factory() as session:
        refs.incref(session, result.object_id)
        session.rollback()
    assert (
        rw.execute(
            "SELECT ref_count FROM objects WHERE id = %s", (str(result.object_id),)
        ).fetchone()[0]
        == 1
    )


def test_complete_promote_recovery(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(6, 6)
    sha, size = hashlib.sha256(payload).hexdigest(), len(payload)
    sealed = manager.store.seal_from(_stage(manager, payload), sha, size)
    assert sealed.is_file()
    file_id = uuid.uuid4()
    rw.execute(
        "INSERT INTO files (id, owner_id, name, size, sha256, mime_type, "
        "status, scan_status, scan_report) "
        "VALUES (%s, %s, 'rec.png', %s, %s, 'image/png', 'quarantined', 'skipped', %s::jsonb)",
        (
            str(file_id),
            user_id,
            size,
            sha,
            '{"structural_verdict": "pass", "scan_status": "skipped"}',
        ),
    )
    with manager.session_factory() as session:
        result = manager.complete_promote(session, file_id)
    assert result.scan_status == "skipped"
    row = rw.execute(
        "SELECT status, object_id FROM files WHERE id = %s", (str(file_id),)
    ).fetchone()
    assert row is not None and row[0] == "ready" and row[1] is not None
    assert rw.execute("SELECT ref_count FROM objects WHERE id = %s", (row[1],)).fetchone()[0] == 1


def test_quarantine_link_tolerates_concurrent_winner(
    sm: object, user_id: str, clamav_mode: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TOCTOU: the shared quarantine entry appears between exists() and link()."""
    import app.storage.service as storage_service

    manager = sm  # type: ignore[assignment]
    payload = _png_bytes(41, 41)
    source = _stage(manager, payload)
    sha = hashlib.sha256(payload).hexdigest()
    quarantine_path = manager.store.quarantine_path(sha)
    real_link = storage_service.os.link
    calls = {"n": 0}

    def racy_link(src: object, dst: object, *args: object, **kwargs: object) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            # Another promote wins the race right before our link.
            real_link(src, dst, *args, **kwargs)
            raise FileExistsError(str(dst))
        real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(storage_service.os, "link", racy_link)
    manager._link_into_quarantine(source, quarantine_path)
    assert calls["n"] == 1  # retry resolved via the existing entry
    assert quarantine_path.is_file()


def test_quarantine_link_tolerates_entry_unlinked_concurrently(
    sm: object, user_id: str, clamav_mode: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TOCTOU: the shared quarantine entry is unlinked between exists() and stat()."""
    manager = sm  # type: ignore[assignment]
    payload = _png_bytes(42, 42)
    source_a = _stage(manager, payload)
    source_b = _stage(manager, payload)
    sha = hashlib.sha256(payload).hexdigest()
    quarantine_path = manager.store.quarantine_path(sha)
    quarantine_path.parent.mkdir(parents=True, exist_ok=True)
    quarantine_path.write_bytes(payload)  # entry from a concurrent promote

    real_stat = Path.stat
    state = {"raced": False}

    def vanishing_stat(self: Path, *args: object, **kwargs: object) -> object:
        if self == quarantine_path and not state["raced"]:
            state["raced"] = True
            quarantine_path.unlink()  # concurrent promote finished and cleaned up
            raise FileNotFoundError(str(self))
        return real_stat(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "stat", vanishing_stat)
    manager._link_into_quarantine(source_b, quarantine_path)
    assert state["raced"]
    assert quarantine_path.is_file()  # re-created on retry
    assert source_a.is_file()
