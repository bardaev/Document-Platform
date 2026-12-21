"""Events append-only privileges for app_rw (DATABASE.md §3.11, review fix 1).

app_rw: SELECT/INSERT + column-level UPDATE(published_at) only; UPDATE of other
columns and DELETE are denied. Retention deletion is a later-stage mechanism.
"""

from __future__ import annotations

import psycopg
import pytest
from psycopg import errors


def _insert_event(rw: psycopg.Connection) -> int:
    row = rw.execute(
        "INSERT INTO events (type, aggregate_type, payload) "
        "VALUES ('job.status_changed', 'job', '{\"k\": 1}'::jsonb) RETURNING seq"
    ).fetchone()
    assert row is not None
    return int(row[0])


def test_app_rw_can_insert_event(rw: psycopg.Connection) -> None:
    seq = _insert_event(rw)
    assert seq > 0


def test_app_rw_can_select_event(rw: psycopg.Connection) -> None:
    seq = _insert_event(rw)
    row = rw.execute("SELECT type, published_at FROM events WHERE seq = %s", (seq,)).fetchone()
    assert row is not None
    assert row[0] == "job.status_changed"
    assert row[1] is None


def test_app_rw_can_update_published_at(rw: psycopg.Connection) -> None:
    seq = _insert_event(rw)
    rw.execute("UPDATE events SET published_at = now() WHERE seq = %s", (seq,))
    row = rw.execute("SELECT published_at FROM events WHERE seq = %s", (seq,)).fetchone()
    assert row is not None
    assert row[0] is not None


def test_app_rw_cannot_update_type(rw: psycopg.Connection) -> None:
    seq = _insert_event(rw)
    with pytest.raises(errors.InsufficientPrivilege):
        rw.execute("UPDATE events SET type = 'tampered' WHERE seq = %s", (seq,))
    row = rw.execute("SELECT type FROM events WHERE seq = %s", (seq,)).fetchone()
    assert row is not None and row[0] == "job.status_changed"


def test_app_rw_cannot_update_payload(rw: psycopg.Connection) -> None:
    seq = _insert_event(rw)
    with pytest.raises(errors.InsufficientPrivilege):
        rw.execute("UPDATE events SET payload = '{}'::jsonb WHERE seq = %s", (seq,))
    row = rw.execute("SELECT payload FROM events WHERE seq = %s", (seq,)).fetchone()
    assert row is not None and row[0] == {"k": 1}


def test_app_rw_cannot_delete_event(rw: psycopg.Connection) -> None:
    seq = _insert_event(rw)
    with pytest.raises(errors.InsufficientPrivilege):
        rw.execute("DELETE FROM events WHERE seq = %s", (seq,))
    assert rw.execute("SELECT count(*) FROM events WHERE seq = %s", (seq,)).fetchone()[0] == 1


def test_app_rw_other_domain_rights_intact(rw: psycopg.Connection, user_id: str) -> None:
    rw.execute(
        "INSERT INTO jobs (owner_id, type, family) VALUES (%s, 'convert', 'office')",
        (user_id,),
    )
    rw.execute("UPDATE jobs SET progress = 10 WHERE owner_id = %s", (user_id,))
    rw.execute("DELETE FROM jobs WHERE owner_id = %s", (user_id,))
    rw.execute("INSERT INTO audit_log (actor_type, action) VALUES ('system', 'test.action')")
    with pytest.raises(errors.InsufficientPrivilege):
        rw.execute("UPDATE audit_log SET action = 'tampered'")
