"""Stage 5.4.0.1 release-gate schema, migration and invariant tests (real PG17)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from alembic import command
from alembic.config import Config

from app.files.models import File
from app.storage.scan.clamav import ClamavResult

from .test_storage_promote import _png_bytes, _stage

ALEMBIC_CFG = Config("/app/alembic.ini")

LEGACY_COLUMNS = (
    "id, owner_id, folder_id, object_id, name, size, sha256, mime_type, declared_ext, "
    "status, scan_status, scan_report, source, origin_job_id, created_at, updated_at, "
    "trashed_at, deleted_at"
)


def _columns(migrator: psycopg.Connection) -> dict[str, tuple[str, str, str | None]]:
    rows = migrator.execute(
        "SELECT column_name, data_type, is_nullable, column_default "
        "FROM information_schema.columns "
        "WHERE table_schema = 'public' AND table_name = 'files' "
        "AND column_name IN ('infected_at', 'scan_history_verified')"
    ).fetchall()
    return {name: (data_type, nullable, default) for name, data_type, nullable, default in rows}


def _seed_legacy_files(rw: psycopg.Connection, owner_id: str) -> dict[str, str]:
    # Existing pre-0004 rows across every file status; clean/ready must still
    # become scan_history_verified=false (clean is not proof of safe history).
    rw.execute(
        "INSERT INTO objects (id, sha256, size, storage_path, ref_count) VALUES "
        "('aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', repeat('1', 64), 10, 'objects/11', 1)"
    )
    rows = [
        (
            "11111111-1111-1111-1111-111111111111",
            "legacy-ready-clean.pdf",
            "ready",
            "clean",
            '{"scan_status":"clean"}',
            "2026-01-01T00:00:00+00:00",
            "2026-01-02T00:00:00+00:00",
            "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa",
            None,
            None,
        ),
        (
            "22222222-2222-2222-2222-222222222222",
            "legacy-ready-infected.pdf",
            "ready",
            "infected",
            '{"scan_status":"infected"}',
            "2026-01-01T00:00:00+00:00",
            "2026-02-03T04:05:06+00:00",
            None,
            None,
            None,
        ),
        (
            "33333333-3333-3333-3333-333333333333",
            "legacy-quarantined-clean.pdf",
            "quarantined",
            "clean",
            '{"scan_status":"clean"}',
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
            None,
            None,
            None,
        ),
        (
            "44444444-4444-4444-4444-444444444444",
            "legacy-staged-pending.pdf",
            "staged",
            "pending",
            None,
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
            None,
            None,
            None,
        ),
        (
            "55555555-5555-5555-5555-555555555555",
            "legacy-trashed-suspicious.pdf",
            "trashed",
            "suspicious",
            '{"scan_status":"suspicious"}',
            "2026-01-01T00:00:00+00:00",
            "2026-01-01T00:00:00+00:00",
            None,
            "2026-03-01T00:00:00+00:00",
            None,
        ),
        (
            "66666666-6666-6666-6666-666666666666",
            "legacy-deleted-infected.pdf",
            "deleted",
            "infected",
            '{"scan_status":"infected"}',
            "2026-01-01T00:00:00+00:00",
            "2026-04-02T03:04:05+00:00",
            None,
            None,
            "2026-04-01T00:00:00+00:00",
        ),
    ]
    for (
        row_id,
        name,
        status,
        scan_status,
        scan_report,
        created_at,
        updated_at,
        object_id,
        trashed_at,
        deleted_at,
    ) in rows:
        rw.execute(
            "INSERT INTO files (id, owner_id, object_id, name, size, sha256, mime_type, "
            "declared_ext, status, scan_status, scan_report, source, created_at, updated_at, "
            "trashed_at, deleted_at) VALUES (%s, %s, %s, %s, 10, %s, 'application/pdf', 'pdf', "
            "%s, %s, %s::jsonb, 'upload', %s, %s, %s, %s)",
            (
                row_id,
                owner_id,
                object_id,
                name,
                "2" * 64,
                status,
                scan_status,
                scan_report,
                created_at,
                updated_at,
                trashed_at,
                deleted_at,
            ),
        )
    return {
        "ready_clean": "11111111-1111-1111-1111-111111111111",
        "ready_infected": "22222222-2222-2222-2222-222222222222",
        "quarantined_clean": "33333333-3333-3333-3333-333333333333",
        "staged_pending": "44444444-4444-4444-4444-444444444444",
        "trashed_suspicious": "55555555-5555-5555-5555-555555555555",
        "deleted_infected": "66666666-6666-6666-6666-666666666666",
    }


def _snapshot_legacy(rw: psycopg.Connection) -> list[tuple[object, ...]]:
    return rw.execute(f"SELECT {LEGACY_COLUMNS} FROM files ORDER BY id").fetchall()


def test_migration_0004_legacy_data_fail_closed_and_preserved(
    rw: psycopg.Connection, user_id: str
) -> None:
    command.downgrade(ALEMBIC_CFG, "0003")
    try:
        ids = _seed_legacy_files(rw, user_id)
        before = _snapshot_legacy(rw)

        command.upgrade(ALEMBIC_CFG, "head")

        assert rw.execute("SELECT version_num FROM alembic_version").fetchone()[0] == "0005"
        assert _snapshot_legacy(rw) == before
        rows = {
            str(row[0]): (row[1], row[2])
            for row in rw.execute(
                "SELECT id, infected_at, scan_history_verified FROM files ORDER BY id"
            ).fetchall()
        }
        for file_id, (_infected_at, verified) in rows.items():
            assert verified is False, file_id
        assert rows[ids["ready_infected"]][0] == datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
        assert rows[ids["deleted_infected"]][0] == datetime(2026, 4, 2, 3, 4, 5, tzinfo=UTC)
        for key in ("ready_clean", "quarantined_clean", "staged_pending", "trashed_suspicious"):
            assert rows[ids[key]][0] is None, key

        # New rows after 0004 use the DB/model default; legacy rows stay false.
        new_id = str(uuid.uuid4())
        inserted = rw.execute(
            "INSERT INTO files (id, owner_id, name, size, sha256, mime_type, status, scan_status) "
            "VALUES (%s, %s, 'new-after-0004.pdf', 10, %s, 'application/pdf', "
            "'quarantined', 'pending') RETURNING infected_at, scan_history_verified",
            (new_id, user_id, "3" * 64),
        ).fetchone()
        assert inserted is not None
        assert inserted[0] is None
        assert inserted[1] is True
    finally:
        command.upgrade(ALEMBIC_CFG, "head")


def test_migration_0004_empty_db_schema_and_downgrade(migrator: psycopg.Connection) -> None:
    command.downgrade(ALEMBIC_CFG, "0003")
    try:
        assert _columns(migrator) == {}
        command.upgrade(ALEMBIC_CFG, "head")
        cols = _columns(migrator)
        assert set(cols) == {"infected_at", "scan_history_verified"}
        assert cols["infected_at"][0] == "timestamp with time zone"
        assert cols["infected_at"][1] == "YES"
        assert cols["scan_history_verified"][0] == "boolean"
        assert cols["scan_history_verified"][1] == "NO"
        assert cols["scan_history_verified"][2] is not None
        assert "true" in cols["scan_history_verified"][2].lower()

        # ORM model is aligned with the real schema types/nullability/defaults.
        table = File.__table__
        assert table.c.infected_at.nullable is True
        assert table.c.scan_history_verified.nullable is False
        assert table.c.scan_history_verified.server_default is not None
        assert "true" in str(table.c.scan_history_verified.server_default.arg).lower()

        command.downgrade(ALEMBIC_CFG, "0003")
        assert _columns(migrator) == {}
    finally:
        command.upgrade(ALEMBIC_CFG, "head")


class _FakeScanner:
    def __init__(self, result: ClamavResult) -> None:
        self.result = result

    def scan_file(self, path: Path) -> ClamavResult:
        return self.result

    def ping(self) -> bool:
        return True


def test_existing_scan_paths_set_infected_marker_and_never_reset_markers(
    sm: object,
    storage_root: Path,
    rw: psycopg.Connection,
    user_id: str,
    clamav_mode: object,
) -> None:
    from app.storage.service import StorageManager

    update_mode = clamav_mode  # type: ignore[assignment]
    base = sm
    factory = base.session_factory  # type: ignore[attr-defined]
    manager = StorageManager(
        storage_root,
        factory,
        clamav_scanner=_FakeScanner(ClamavResult(status="infected", threat="EICAR-Test")),
    )
    update_mode("required")  # type: ignore[operator]
    with manager.session_factory() as session:
        result = manager.promote(
            session,
            source=_stage(manager, _png_bytes()),
            owner_id=uuid.UUID(user_id),
            name="infected.png",
        )
    row = rw.execute(
        "SELECT status, scan_status, infected_at, scan_history_verified FROM files WHERE id = %s",
        (str(result.file_id),),
    ).fetchone()
    assert row is not None
    assert row[0] == "quarantined" and row[1] == "infected"
    assert row[2] is not None and row[3] is True
    first_infected_at = row[2]

    # Simulate a legacy/blocked row whose history was explicitly unverified.
    rw.execute(
        "UPDATE files SET scan_history_verified = false WHERE id = %s",
        (str(result.file_id),),
    )
    # A clean rescan must neither clear infected_at nor flip false -> true.
    update_mode("off")  # type: ignore[operator]
    with manager.session_factory() as session:
        clean_report = manager.rescan(session, result.file_id)
    assert clean_report.scan_status in ("clean", "skipped")
    after_clean = rw.execute(
        "SELECT infected_at, scan_history_verified FROM files WHERE id = %s",
        (str(result.file_id),),
    ).fetchone()
    assert after_clean is not None
    assert after_clean[0] == first_infected_at
    assert after_clean[1] is False

    # A repeated infected verdict uses COALESCE(infected_at, now()), keeping the
    # first timestamp and never resurrecting scan_history_verified=false.
    update_mode("required")  # type: ignore[operator]
    with manager.session_factory() as session:
        infected_report = manager.rescan(session, result.file_id)
    assert infected_report.scan_status == "infected"
    after_infected = rw.execute(
        "SELECT infected_at, scan_history_verified FROM files WHERE id = %s",
        (str(result.file_id),),
    ).fetchone()
    assert after_infected is not None
    assert after_infected[0] == first_infected_at
    assert after_infected[1] is False
