"""Real PostgreSQL concurrency regressions for release-gate finalization locks."""

from __future__ import annotations

import threading
import time
import uuid
from pathlib import Path
from typing import Any

import psycopg
import pytest

from app.files.models import File
from app.storage.errors import ScanBlocked
from app.storage.scan.clamav import ClamavResult
from app.storage.service import StorageManager

from .conftest import connect
from .test_files_release_gate_recovery import (
    _insert_quarantined,
    _object_ref_count,
    _ready_events,
    _state,
)


class _InfectedScanner:
    def scan_file(self, path: Path) -> ClamavResult:
        return ClamavResult(status="infected", threat="EICAR-Test")

    def ping(self) -> bool:
        return True


def _wait_for_advisory_waiter(rw: psycopg.Connection, *, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = rw.execute(
            "SELECT count(*) FROM pg_locks l "
            "JOIN pg_stat_activity a ON a.pid = l.pid "
            "WHERE l.locktype = 'advisory' AND NOT l.granted "
            "AND a.datname = current_database() "
            "AND a.query ILIKE '%pg_advisory_xact_lock%'"
        ).fetchone()[0]
        if found:
            return
        time.sleep(0.02)
    raise AssertionError("transaction did not block on folder-tree advisory lock")


def _wait_for_file_row_lock_waiter(rw: psycopg.Connection, *, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        found = rw.execute(
            "SELECT count(*) FROM pg_stat_activity a "
            "WHERE a.datname = current_database() AND a.pid <> pg_backend_pid() "
            "AND a.wait_event_type = 'Lock' "
            "AND a.query ILIKE '%FROM files%' AND a.query ILIKE '%FOR UPDATE%'"
        ).fetchone()[0]
        if found:
            return
        time.sleep(0.02)
    raise AssertionError("transaction did not block on files row FOR UPDATE")


def _run(fn: Any) -> tuple[threading.Thread, dict[str, Any], list[BaseException]]:
    results: dict[str, Any] = {}
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            results["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 — preserve exception for assertion
            errors.append(exc)

    thread = threading.Thread(target=worker)
    thread.start()
    return thread, results, errors


def test_infected_verdict_committed_while_recovery_waits_for_file_lock(
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    user_id: str,
) -> None:
    """A: infected transaction commits before recovery gets File FOR UPDATE."""
    manager = StorageManager(storage_root, sm.session_factory)  # type: ignore[attr-defined]
    q = _insert_quarantined(
        manager,
        rw,
        user_id,
        "race-infected-first.png",
        scan_history_verified=True,
        infected_at=None,
        saved_report=True,
        existing_object=True,
    )
    before = _state(rw, q.file_id)
    assert before[0] == "quarantined" and before[1] is None
    assert _object_ref_count(rw, q.sha) == 1

    infected_conn = connect("app_rw", autocommit=False)
    try:
        infected_conn.execute(
            "UPDATE files SET scan_status = 'infected', "
            "infected_at = COALESCE(infected_at, now()), "
            "scan_report = %s::jsonb WHERE id = %s",
            ('{"structural_verdict":"pass","scan_status":"infected"}', q.file_id),
        )
        thread, _results, errors = _run(lambda: _recover(manager, uuid.UUID(q.file_id)))
        _wait_for_file_row_lock_waiter(rw)
        infected_conn.commit()
        thread.join(timeout=30)
        assert not thread.is_alive()
    finally:
        infected_conn.close()

    assert len(errors) == 1 and isinstance(errors[0], ScanBlocked)
    after = _state(rw, q.file_id)
    assert after[0] == "quarantined" and after[1] is None
    assert after[2] == "infected" and after[3] is not None
    assert after[4] is True
    assert _object_ref_count(rw, q.sha) == 1
    assert _ready_events(rw, q.file_id) == 0
    assert q.quarantine_path.is_file()


def test_recovery_wins_file_lock_first_then_infected_rescan_blocks_release(
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """B: recovery locks File first; infected rescan waits, commits later; no re-release."""
    update_mode = clamav_mode  # type: ignore[assignment]
    manager = StorageManager(storage_root, sm.session_factory)  # type: ignore[attr-defined]
    q = _insert_quarantined(
        manager,
        rw,
        user_id,
        "race-recovery-first.png",
        scan_history_verified=True,
        infected_at=None,
        saved_report=True,
        existing_object=False,
    )
    recovery_holds_locks = threading.Event()
    release_recovery = threading.Event()
    real_seal = manager.store.seal_from

    def gated_seal(source: Path, sha256: str, size: int) -> Path:
        recovery_holds_locks.set()
        assert release_recovery.wait(timeout=30)
        return real_seal(source, sha256, size)

    monkeypatch.setattr(manager.store, "seal_from", gated_seal)
    update_mode("required")  # type: ignore[operator]
    infected_manager = StorageManager(
        storage_root,
        manager.session_factory,
        clamav_scanner=_InfectedScanner(),
    )

    recovery_thread, recovery_results, recovery_errors = _run(
        lambda: _complete(manager, uuid.UUID(q.file_id))
    )
    assert recovery_holds_locks.wait(timeout=30), "recovery never reached seal under locks"

    scan_thread, _scan_results, scan_errors = _run(
        lambda: _rescan(infected_manager, uuid.UUID(q.file_id))
    )
    _wait_for_advisory_waiter(rw)
    release_recovery.set()
    recovery_thread.join(timeout=30)
    scan_thread.join(timeout=30)
    assert not recovery_thread.is_alive() and not scan_thread.is_alive()
    assert not recovery_errors, recovery_errors
    assert not scan_errors, scan_errors
    assert not recovery_results["value"].quarantined

    after_recovery = _state(rw, q.file_id)
    assert after_recovery[0] == "ready"
    assert after_recovery[1] is not None
    assert _object_ref_count(rw, q.sha) == 1
    assert _ready_events(rw, q.file_id) == 1
    assert after_recovery[3] is not None
    assert after_recovery[2] == "infected"
    object_id = after_recovery[1]
    infected_at = after_recovery[3]

    # Subsequent recovery/complete/direct attach must all refuse the infected file
    # and must not add ref_count/object_id/file.ready again.
    with manager.session_factory() as session, pytest.raises(ScanBlocked):
        manager.recover_pending_promote(session, uuid.UUID(q.file_id))
    with manager.session_factory() as session, pytest.raises(ScanBlocked):
        manager.complete_promote(session, uuid.UUID(q.file_id))
    with manager.session_factory() as session, pytest.raises(ScanBlocked):
        file = session.get(File, uuid.UUID(q.file_id))
        assert file is not None
        manager._attach_object(session, file, q.sha, q.size, q.report)

    final = _state(rw, q.file_id)
    assert final[0] == "ready" and final[1] == object_id
    assert final[2] == "infected" and final[3] == infected_at and final[4] is True
    assert _object_ref_count(rw, q.sha) == 1
    assert _ready_events(rw, q.file_id) == 1


def test_legacy_unverified_concurrent_clean_rescan_cannot_flip_marker_or_ready(
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C/D: clean-rescan holds File lock first; recovery waits and sees false marker."""
    update_mode = clamav_mode  # type: ignore[assignment]
    update_mode("off")  # type: ignore[operator]
    manager = StorageManager(storage_root, sm.session_factory)  # type: ignore[attr-defined]
    rescan_manager = StorageManager(storage_root, sm.session_factory)  # type: ignore[attr-defined]
    q = _insert_quarantined(
        manager,
        rw,
        user_id,
        "race-legacy-clean.png",
        scan_history_verified=False,
        infected_at=None,
        saved_report=True,
        existing_object=True,
    )
    before = _state(rw, q.file_id)
    assert before[4] is False and before[1] is None
    assert _object_ref_count(rw, q.sha) == 1

    rescan_locked = threading.Event()
    release_rescan = threading.Event()
    real_record = rescan_manager._record_scan_report

    def gated_record(session: object, file: File, report: Any) -> None:
        rescan_locked.set()
        assert release_rescan.wait(timeout=30)
        real_record(session, file, report)  # type: ignore[arg-type]

    monkeypatch.setattr(rescan_manager, "_record_scan_report", gated_record)
    scan_thread, scan_results, scan_errors = _run(
        lambda: _rescan(rescan_manager, uuid.UUID(q.file_id))
    )
    assert rescan_locked.wait(timeout=30), "clean rescan never locked File"

    recovery_thread, _recovery_results, recovery_errors = _run(
        lambda: _complete(manager, uuid.UUID(q.file_id))
    )
    _wait_for_advisory_waiter(rw)
    release_rescan.set()
    scan_thread.join(timeout=30)
    recovery_thread.join(timeout=30)
    assert not scan_thread.is_alive() and not recovery_thread.is_alive()
    assert not scan_errors, scan_errors
    assert scan_results["value"].ready_allowed
    assert len(recovery_errors) == 1 and isinstance(recovery_errors[0], ScanBlocked)

    after = _state(rw, q.file_id)
    assert after[0] == "quarantined" and after[1] is None
    assert after[3] is None
    assert after[4] is False
    assert _object_ref_count(rw, q.sha) == 1
    assert _ready_events(rw, q.file_id) == 0
    assert q.quarantine_path.is_file()


def _recover(manager: StorageManager, file_id: uuid.UUID) -> Any:
    with manager.session_factory() as session:
        return manager.recover_pending_promote(session, file_id)


def _complete(manager: StorageManager, file_id: uuid.UUID) -> Any:
    with manager.session_factory() as session:
        return manager.complete_promote(session, file_id)


def _rescan(manager: StorageManager, file_id: uuid.UUID) -> Any:
    with manager.session_factory() as session:
        return manager.rescan(session, file_id)
