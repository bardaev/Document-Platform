"""Direct SQL trigger/constraint/cycle tests on real PostgreSQL 17 (Stage 5.4.3)."""

from __future__ import annotations

import threading
import uuid
from datetime import UTC, datetime

import psycopg
import pytest

from .conftest import connect
from .test_files_mutations_api import _user


def _folder(
    rw: psycopg.Connection,
    owner_id: str,
    name: str,
    *,
    parent_id: str | None = None,
    trashed_at: datetime | None = None,
    deleted_at: datetime | None = None,
) -> str:
    folder_id = str(uuid.uuid4())
    batch_id: str | None = None
    if trashed_at is not None:
        batch_id = str(uuid.uuid4())
        rw.execute(
            "INSERT INTO trash_batches (id, owner_id, root_type, root_id, actor_id, created_at) "
            "VALUES (%s, %s, 'folder', %s, NULL, %s)",
            (batch_id, owner_id, folder_id, trashed_at),
        )
    rw.execute(
        "INSERT INTO folders (id, owner_id, parent_id, name, trashed_at, "
        "trash_batch_id, deleted_at) VALUES (%s, %s, %s, %s, %s, %s, %s)",
        (folder_id, owner_id, parent_id, name, trashed_at, batch_id, deleted_at),
    )
    return folder_id


def _has_cycle(rw: psycopg.Connection) -> bool:
    return (
        rw.execute(
            """
            WITH RECURSIVE walk AS (
                SELECT id AS start_id, parent_id AS cur_id,
                       ARRAY[id] AS visited, false AS cycle
                FROM folders WHERE parent_id IS NOT NULL
                UNION ALL
                SELECT w.start_id, f.parent_id, w.visited || f.id, f.id = ANY(w.visited)
                FROM walk w JOIN folders f ON f.id = w.cur_id
                WHERE NOT w.cycle
            )
            SELECT 1 FROM walk WHERE cycle LIMIT 1
            """
        ).fetchone()
        is not None
    )


def test_trigger_blocks_direct_sql_self_descendant_and_cross_owner(
    rw: psycopg.Connection,
) -> None:
    trigger = rw.execute(
        "SELECT tgname FROM pg_trigger WHERE tgrelid = 'folders'::regclass "
        "AND tgname = 'folders_no_cycle' AND NOT tgisinternal"
    ).fetchone()
    assert trigger is not None
    function = rw.execute(
        "SELECT proname FROM pg_proc WHERE proname = 'folders_no_cycle'"
    ).fetchone()
    assert function is not None

    owner = _user(rw)
    other = _user(rw)

    # Direct SQL self-reference on INSERT.
    self_id = str(uuid.uuid4())
    with pytest.raises(psycopg.errors.CheckViolation):
        rw.execute(
            "INSERT INTO folders (id, owner_id, parent_id, name) VALUES (%s, %s, %s, 'self')",
            (self_id, owner["id"], self_id),
        )
    assert rw.execute("SELECT count(*) FROM folders WHERE id = %s", (self_id,)).fetchone()[0] == 0

    # Direct SQL move into a descendant and self-reference on UPDATE.
    root = _folder(rw, owner["id"], "root")
    child = _folder(rw, owner["id"], "child", parent_id=root)
    grand = _folder(rw, owner["id"], "grand", parent_id=child)
    with pytest.raises(psycopg.errors.CheckViolation):
        rw.execute("UPDATE folders SET parent_id = %s WHERE id = %s", (grand, root))
    with pytest.raises(psycopg.errors.CheckViolation):
        rw.execute("UPDATE folders SET parent_id = %s WHERE id = %s", (child, child))
    assert rw.execute("SELECT parent_id FROM folders WHERE id = %s", (root,)).fetchone()[0] is None
    assert rw.execute("SELECT parent_id FROM folders WHERE id = %s", (child,)).fetchone()[
        0
    ] == uuid.UUID(root)

    # Direct SQL cross-owner insert/update.
    foreign = _folder(rw, other["id"], "foreign")
    with pytest.raises(psycopg.errors.CheckViolation):
        rw.execute(
            "INSERT INTO folders (owner_id, parent_id, name) VALUES (%s, %s, 'cross')",
            (owner["id"], foreign),
        )
    own = _folder(rw, owner["id"], "own")
    with pytest.raises(psycopg.errors.CheckViolation):
        rw.execute("UPDATE folders SET parent_id = %s WHERE id = %s", (foreign, own))
    assert rw.execute("SELECT parent_id FROM folders WHERE id = %s", (own,)).fetchone()[0] is None

    # Reparenting a parent to another owner while children remain is rejected.
    foreign_child = _folder(rw, other["id"], "foreign-child", parent_id=foreign)
    with pytest.raises(psycopg.errors.CheckViolation):
        rw.execute(
            "UPDATE folders SET owner_id = %s WHERE id = %s",
            (owner["id"], foreign),
        )
    assert rw.execute("SELECT owner_id FROM folders WHERE id = %s", (foreign,)).fetchone()[
        0
    ] == uuid.UUID(other["id"])
    assert rw.execute("SELECT parent_id FROM folders WHERE id = %s", (foreign_child,)).fetchone()[
        0
    ] == uuid.UUID(foreign)
    assert not _has_cycle(rw)


def test_folder_checks_and_partial_unique_index(rw: psycopg.Connection) -> None:
    owner = _user(rw)
    now = datetime.now(UTC)
    # trashed_at requires a batch.
    with pytest.raises(psycopg.errors.CheckViolation):
        rw.execute(
            "INSERT INTO folders (owner_id, name, trashed_at) VALUES (%s, 'no-batch', %s)",
            (owner["id"], now),
        )
    # deleted_at requires trashed_at.
    with pytest.raises(psycopg.errors.CheckViolation):
        rw.execute(
            "INSERT INTO folders (owner_id, name, deleted_at) VALUES (%s, 'tomb', %s)",
            (owner["id"], now),
        )

    active = _folder(rw, owner["id"], "same-name")
    # Trashed/deleted names do not reserve the active namespace.
    trashed1 = _folder(rw, owner["id"], "same-name-2", trashed_at=now)
    _ = trashed1
    # Two trashed folders with the same parent/name are allowed.
    trashed_a = _folder(rw, owner["id"], "dup-trash", trashed_at=now)
    trashed_b = _folder(rw, owner["id"], "dup-trash", trashed_at=now)
    assert trashed_a != trashed_b
    # Active duplicate is still rejected (and root parent NULL is covered).
    with pytest.raises(psycopg.errors.UniqueViolation):
        _folder(rw, owner["id"], "same-name")
    # An active folder may share its name with a trashed/deleted folder.
    _folder(rw, owner["id"], "dup-trash")
    assert active


def test_concurrent_direct_sql_moves_cannot_commit_a_cycle(rw: psycopg.Connection) -> None:
    owner = _user(rw)
    a = _folder(rw, owner["id"], "direct-a")
    b = _folder(rw, owner["id"], "direct-b")
    barrier = threading.Barrier(2)
    results: list[tuple[str, str]] = [("", "")] * 2

    def worker(index: int) -> None:
        conn = connect("app_rw", autocommit=False)
        try:
            barrier.wait(timeout=10)
            try:
                if index == 0:
                    conn.execute("UPDATE folders SET parent_id = %s WHERE id = %s", (b, a))
                else:
                    conn.execute("UPDATE folders SET parent_id = %s WHERE id = %s", (a, b))
                conn.commit()
                results[index] = ("ok", "")
            except psycopg.Error as exc:
                conn.rollback()
                results[index] = ("error", type(exc).__name__)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    for thread in threads:
        assert not thread.is_alive(), "direct SQL concurrent move deadlocked/hung"

    assert sum(1 for result in results if result[0] == "ok") <= 1, results
    assert any(
        result[0] == "error" and result[1] in {"CheckViolation", "DeadlockDetected"}
        for result in results
    ), results
    assert not _has_cycle(rw)
    # The trigger is still enforced after the race.
    with pytest.raises(psycopg.errors.CheckViolation):
        rw.execute("UPDATE folders SET parent_id = %s WHERE id = %s", (a, a))
