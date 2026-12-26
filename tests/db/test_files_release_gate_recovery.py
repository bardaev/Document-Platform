"""Recovery/attach release-gate regression tests (Stage 5.4.0.1 D-049-O3)."""

from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import psycopg
import pytest

from app.files.models import File
from app.storage.errors import ScanBlocked
from app.storage.scan.structural import ScanReport
from app.storage.service import StorageManager

from .test_storage_promote import _png_bytes


@dataclass
class _Quarantined:
    file_id: str
    sha: str
    size: int
    report: ScanReport
    quarantine_path: Path
    existing_object_id: str | None


def _clean_report() -> ScanReport:
    return ScanReport(
        structural_verdict="pass",
        scan_status="skipped",
        mime="image/png",
        format_key="png",
        declared_ext="png",
    )


def _insert_quarantined(
    manager: StorageManager,
    rw: psycopg.Connection,
    owner_id: str,
    name: str,
    *,
    scan_history_verified: bool,
    infected_at: datetime | None = None,
    saved_report: bool = True,
    existing_object: bool = False,
    payload: bytes | None = None,
) -> _Quarantined:
    raw = payload if payload is not None else _png_bytes()
    sha = hashlib.sha256(raw).hexdigest()
    quarantine_path = manager.store.quarantine_path(sha)
    quarantine_path.parent.mkdir(parents=True, exist_ok=True)
    quarantine_path.write_bytes(raw)
    report = _clean_report()
    file_id = str(uuid.uuid4())
    object_id: str | None = None
    if existing_object:
        object_id = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO objects (id, sha256, size, storage_path, ref_count) "
            "VALUES (%s, %s, %s, %s, 1)",
            (object_id, sha, len(raw), f"objects/{sha[:2]}/{sha[2:4]}/{sha}"),
        )
    rw.execute(
        "INSERT INTO files (id, owner_id, object_id, name, size, sha256, mime_type, "
        "declared_ext, status, scan_status, scan_report, source, infected_at, "
        "scan_history_verified) VALUES (%s, %s, NULL, %s, %s, %s, 'image/png', 'png', "
        "'quarantined', %s, %s::jsonb, 'upload', %s, %s)",
        (
            file_id,
            owner_id,
            name,
            len(raw),
            sha,
            "skipped" if saved_report else "pending",
            json.dumps(report.model_dump()) if saved_report else None,
            infected_at,
            scan_history_verified,
        ),
    )
    return _Quarantined(
        file_id=file_id,
        sha=sha,
        size=len(raw),
        report=report,
        quarantine_path=quarantine_path,
        existing_object_id=object_id,
    )


def _state(rw: psycopg.Connection, file_id: str) -> tuple[object, ...]:
    row = rw.execute(
        "SELECT status, object_id, scan_status, infected_at, scan_history_verified "
        "FROM files WHERE id = %s",
        (file_id,),
    ).fetchone()
    assert row is not None
    return tuple(row)


def _object_ref_count(rw: psycopg.Connection, sha: str) -> int | None:
    row = rw.execute("SELECT ref_count FROM objects WHERE sha256 = %s", (sha,)).fetchone()
    return None if row is None else int(row[0])


def _ready_events(rw: psycopg.Connection, file_id: str) -> int:
    row = rw.execute(
        "SELECT count(*) FROM events WHERE aggregate_id = %s AND type = 'file.ready'",
        (file_id,),
    ).fetchone()
    assert row is not None
    return int(row[0])


@pytest.mark.parametrize(
    "blocked_kwargs",
    [
        {"scan_history_verified": False, "infected_at": None},
        {
            "scan_history_verified": True,
            "infected_at": datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC),
        },
    ],
    ids=["unverified", "infected"],
)
def test_recover_pending_rejects_blocked_saved_clean_report(
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    user_id: str,
    blocked_kwargs: dict[str, object],
) -> None:
    manager = StorageManager(storage_root, sm.session_factory)  # type: ignore[attr-defined]
    q = _insert_quarantined(
        manager,
        rw,
        user_id,
        f"blocked-{uuid.uuid4()}.png",
        existing_object=True,
        **blocked_kwargs,  # type: ignore[arg-type]
    )
    before = _state(rw, q.file_id)
    assert before[0] == "quarantined" and before[1] is None
    assert _object_ref_count(rw, q.sha) == 1

    for _ in range(2):
        with manager.session_factory() as session, pytest.raises(ScanBlocked):
            manager.recover_pending_promote(session, uuid.UUID(q.file_id))

    assert _state(rw, q.file_id) == before
    assert _object_ref_count(rw, q.sha) == 1
    assert _ready_events(rw, q.file_id) == 0
    assert q.quarantine_path.is_file()


def test_recover_pending_rejects_unverified_after_clean_rescan(
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
) -> None:
    update_mode = clamav_mode  # type: ignore[assignment]
    update_mode("off")  # type: ignore[operator]
    manager = StorageManager(storage_root, sm.session_factory)  # type: ignore[attr-defined]
    q = _insert_quarantined(
        manager,
        rw,
        user_id,
        "unverified-rescan.png",
        scan_history_verified=False,
        saved_report=False,
        existing_object=True,
    )
    before = _state(rw, q.file_id)
    assert before[1] is None and before[4] is False

    with manager.session_factory() as session:
        clean = manager.rescan(session, uuid.UUID(q.file_id))
    assert clean.ready_allowed
    after_rescan = _state(rw, q.file_id)
    assert after_rescan[0] == "quarantined"
    assert after_rescan[1] is None
    assert after_rescan[2] == clean.scan_status
    assert after_rescan[4] is False

    for _ in range(2):
        with manager.session_factory() as session, pytest.raises(ScanBlocked):
            manager.recover_pending_promote(session, uuid.UUID(q.file_id))
        with manager.session_factory() as session:
            again = manager.rescan(session, uuid.UUID(q.file_id))
        assert again.ready_allowed
        latest = _state(rw, q.file_id)
        assert latest[0] == "quarantined" and latest[1] is None and latest[4] is False

    assert _object_ref_count(rw, q.sha) == 1
    assert _ready_events(rw, q.file_id) == 0
    assert q.quarantine_path.is_file()


@pytest.mark.parametrize(
    "blocked_kwargs",
    [
        {"scan_history_verified": False, "infected_at": None},
        {
            "scan_history_verified": True,
            "infected_at": datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC),
        },
    ],
    ids=["unverified", "infected"],
)
def test_direct_attach_rejects_blocked_file(
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    user_id: str,
    blocked_kwargs: dict[str, object],
) -> None:
    manager = StorageManager(storage_root, sm.session_factory)  # type: ignore[attr-defined]
    q = _insert_quarantined(
        manager,
        rw,
        user_id,
        f"direct-{uuid.uuid4()}.png",
        existing_object=True,
        **blocked_kwargs,  # type: ignore[arg-type]
    )
    before = _state(rw, q.file_id)
    assert _object_ref_count(rw, q.sha) == 1

    with manager.session_factory() as session, pytest.raises(ScanBlocked):
        file = session.get(File, uuid.UUID(q.file_id))
        assert file is not None
        manager._attach_object(session, file, q.sha, q.size, q.report)
        session.commit()

    assert _state(rw, q.file_id) == before
    assert _object_ref_count(rw, q.sha) == 1
    assert _ready_events(rw, q.file_id) == 0
    assert q.quarantine_path.is_file()


def test_new_verified_file_still_reaches_ready_via_recovery(
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    user_id: str,
) -> None:
    manager = StorageManager(storage_root, sm.session_factory)  # type: ignore[attr-defined]
    q = _insert_quarantined(
        manager,
        rw,
        user_id,
        "new-verified.png",
        scan_history_verified=True,
        infected_at=None,
    )
    with manager.session_factory() as session:
        result = manager.recover_pending_promote(session, uuid.UUID(q.file_id))

    assert not result.quarantined
    row = _state(rw, q.file_id)
    assert row[0] == "ready"
    assert row[1] is not None
    assert row[2] == "skipped"
    assert row[3] is None
    assert row[4] is True
    assert _object_ref_count(rw, q.sha) == 1
    assert _ready_events(rw, q.file_id) == 1
