"""complete_promote content integrity (audit regression): a quarantined file
must NEVER become ready when the quarantine content or the existing dedup
object does not match the sha256/size recorded in the DB.
"""

from __future__ import annotations

import hashlib
import uuid

import psycopg
import pytest

from app.storage.errors import ObjectCorrupted

from .test_storage_promote import _png_bytes, _stage

_SCAN_REPORT = '{"structural_verdict": "pass", "scan_status": "skipped"}'


def _quarantined_row(
    rw: psycopg.Connection, user_id: str, sha: str, size: int, name: str
) -> uuid.UUID:
    file_id = uuid.uuid4()
    rw.execute(
        "INSERT INTO files (id, owner_id, name, size, sha256, mime_type, "
        "status, scan_status, scan_report) "
        "VALUES (%s, %s, %s, %s, %s, 'image/png', 'quarantined', 'skipped', %s::jsonb)",
        (str(file_id), user_id, name, size, sha, _SCAN_REPORT),
    )
    return file_id


def test_complete_promote_rejects_tampered_quarantine_same_size(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(6, 6)
    sha, size = hashlib.sha256(payload).hexdigest(), len(payload)
    quarantine = manager.store.quarantine_path(sha)
    quarantine.parent.mkdir(parents=True, exist_ok=True)
    quarantine.write_bytes(b"X" * size)  # same size, different content
    file_id = _quarantined_row(rw, user_id, sha, size, "tampered.png")

    with manager.session_factory() as session, pytest.raises(ObjectCorrupted):
        manager.complete_promote(session, file_id)
    row = rw.execute(
        "SELECT status, object_id FROM files WHERE id = %s", (str(file_id),)
    ).fetchone()
    assert row[0] == "quarantined" and row[1] is None
    assert not manager.store.exists(sha)
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 0


def test_complete_promote_rejects_corrupted_existing_object(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(7, 7)
    sha, size = hashlib.sha256(payload).hexdigest(), len(payload)
    sealed = manager.store.seal_from(_stage(manager, payload), sha, size)
    sealed.chmod(0o644)
    sealed.write_bytes(b"Y" * size)  # corruption preserves size
    sealed.chmod(0o444)
    file_id = _quarantined_row(rw, user_id, sha, size, "dedup-corrupt.png")

    with manager.session_factory() as session, pytest.raises(ObjectCorrupted):
        manager.complete_promote(session, file_id)
    row = rw.execute(
        "SELECT status, object_id FROM files WHERE id = %s", (str(file_id),)
    ).fetchone()
    assert row[0] == "quarantined" and row[1] is None
    assert rw.execute("SELECT count(*) FROM objects").fetchone()[0] == 0


def test_promote_rejects_quarantine_content_mismatch(
    sm: object, rw: psycopg.Connection, user_id: str, clamav_mode: object
) -> None:
    """Dedup path: existing object corrupted (same size) must fail promote."""
    from app.storage.service import StorageManager

    manager: StorageManager = sm  # type: ignore[assignment]
    payload = _png_bytes(8, 8)
    sha, size = hashlib.sha256(payload).hexdigest(), len(payload)
    sealed = manager.store.seal_from(_stage(manager, payload), sha, size)
    sealed.chmod(0o644)
    sealed.write_bytes(b"Z" * size)
    sealed.chmod(0o444)

    with manager.session_factory() as session, pytest.raises(ObjectCorrupted):
        manager.promote(
            session,
            source=_stage(manager, payload),
            owner_id=uuid.UUID(user_id),
            name="dedup-fail.png",
        )
    assert rw.execute("SELECT count(*) FROM files WHERE status = 'ready'").fetchone()[0] == 0
