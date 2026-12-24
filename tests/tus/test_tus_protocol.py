"""End-to-end tus 1.0.0 against REAL tusd behind REAL Caddy (stage 4, D-044).

Client runs inside the api container (http://caddy) — no host ports needed.
Covers: discovery, auth enforcement, create/chunks/HEAD/resume after a broken
connection, wrong offset, chunk replay, termination, expiry cleanup, deferred
length, max-size, internal-endpoint isolation, foreign-status protection.
"""

from __future__ import annotations

import subprocess
import time
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest

from .conftest import (
    create_upload,
    head_offset,
    patch_chunk,
    tus_headers,
    upload_id,
    upload_status,
)

CHUNK = 1024 * 1024  # 1 MiB


def test_options_discovery(client: httpx.Client) -> None:
    resp = client.options("/files/tus/")
    assert resp.status_code in (200, 204)
    assert resp.headers["Tus-Version"] == "1.0.0"
    extensions = resp.headers["Tus-Extension"]
    assert "creation" in extensions
    assert "termination" in extensions
    # D-044: tusd 2.5 has no expiration extension; TTL is server-side.
    assert "expiration" not in extensions
    assert int(resp.headers["Tus-Max-Size"]) == 5368709120


def test_create_without_auth_rejected(client: httpx.Client) -> None:
    resp = client.post(
        "/files/tus/",
        headers={"Tus-Resumable": "1.0.0", "Upload-Length": "1024"},
    )
    assert resp.status_code == 401


def test_create_with_forged_token_rejected(client: httpx.Client) -> None:
    resp = client.post(
        "/files/tus/",
        headers={
            "Tus-Resumable": "1.0.0",
            "Upload-Length": "1024",
            "Authorization": "Bearer forged.token.value",
        },
    )
    assert resp.status_code == 401


def test_max_size_enforced(client: httpx.Client, auth: str) -> None:
    resp = client.post(
        "/files/tus/",
        headers=tus_headers(auth, {"Upload-Length": str(5368709120 + 1)}),
    )
    assert resp.status_code == 413


def test_full_resumable_flow_with_broken_connection(
    client: httpx.Client, auth: str, rw: psycopg.Connection
) -> None:
    size = 3 * CHUNK
    location = create_upload(client, auth, size, "resume.bin")
    sid = upload_id(location)

    resp = patch_chunk(client, auth, location, 0, b"a" * CHUNK)
    assert resp.status_code == 204
    assert int(resp.headers["Upload-Offset"]) == CHUNK
    assert head_offset(client, auth, location) == CHUNK

    # Broken connection mid-PATCH: declare 2 MiB, send 1 MiB, then die.
    def broken_body():
        yield b"b" * CHUNK
        raise ConnectionError("simulated connection loss")

    with pytest.raises((httpx.HTTPError, ConnectionError)):
        client.patch(
            location,
            headers=tus_headers(
                auth,
                {
                    "Upload-Offset": str(CHUNK),
                    "Content-Type": "application/offset+octet-stream",
                    "Content-Length": str(2 * CHUNK),
                },
            ),
            content=broken_body(),
        )
    # tusd persisted exactly the bytes it received; resume from HEAD offset.
    offset = head_offset(client, auth, location)
    assert offset == 2 * CHUNK
    resp = patch_chunk(client, auth, location, offset, b"c" * (size - offset))
    assert resp.status_code == 204
    assert int(resp.headers["Upload-Offset"]) == size

    status = upload_status(client, auth, sid)
    assert status["status"] == "finished"
    assert status["offset"] == size
    assert status["file_id"] is not None
    assert status["scan_status"] in ("clean", "skipped")  # structural pass, clamav off
    assert status["sha256"] is not None
    row = rw.execute("SELECT status FROM files WHERE id = %s", (status["file_id"],)).fetchone()
    assert row[0] == "ready"
    assert rw.execute("SELECT count(*) FROM events WHERE type = 'file.scan'").fetchone()[0] >= 1


def test_wrong_offset_and_chunk_replay_rejected(client: httpx.Client, auth: str) -> None:
    location = create_upload(client, auth, 2 * CHUNK)
    resp = patch_chunk(client, auth, location, 0, b"x" * CHUNK)
    assert resp.status_code == 204
    # Wrong offset (gap) -> 409 Conflict.
    resp = patch_chunk(client, auth, location, CHUNK + 1, b"y" * 10)
    assert resp.status_code == 409
    # Replay of the already-applied chunk at the old offset -> 409.
    resp = patch_chunk(client, auth, location, 0, b"x" * CHUNK)
    assert resp.status_code == 409
    assert head_offset(client, auth, location) == CHUNK


def test_terminate_and_repeat(client: httpx.Client, auth: str) -> None:
    location = create_upload(client, auth, CHUNK)
    sid = upload_id(location)
    patch_chunk(client, auth, location, 0, b"z" * 1024)
    resp = client.delete(location, headers=tus_headers(auth))
    assert resp.status_code == 204
    # post-terminate is an ASYNC tusd notification: poll until it lands.
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        status = upload_status(client, auth, sid)
        if status["status"] == "cancelled":
            break
        time.sleep(0.2)
    assert status["status"] == "cancelled"
    # Repeated termination is safe (tusd: upload gone -> 404/410).
    resp = client.delete(location, headers=tus_headers(auth))
    assert resp.status_code in (204, 404, 410)
    resp = client.head(location, headers=tus_headers(auth))
    assert resp.status_code in (404, 410)


def test_deferred_length_upload(client: httpx.Client, auth: str) -> None:
    resp = client.post(
        "/files/tus/",
        headers=tus_headers(
            auth, {"Upload-Defer-Length": "1", "Upload-Metadata": "filename ZGVmZXIuYmlu"}
        ),
    )
    assert resp.status_code == 201, resp.text
    location = resp.headers["Location"]
    sid = upload_id(location)
    resp = patch_chunk(client, auth, location, 0, b"d" * 2048)
    assert resp.status_code == 204
    # Declare the final length, then send the remainder.
    resp = client.patch(
        location,
        headers=tus_headers(
            auth,
            {
                "Upload-Offset": "2048",
                "Upload-Length": "4096",
                "Content-Type": "application/offset+octet-stream",
            },
        ),
        content=b"e" * 2048,
    )
    assert resp.status_code == 204, resp.text
    status = upload_status(client, auth, sid)
    assert status["status"] == "finished"
    assert status["declared_size"] == 4096


def test_expired_session_cleanup(client: httpx.Client, auth: str, rw: psycopg.Connection) -> None:
    location = create_upload(client, auth, CHUNK)
    sid = upload_id(location)
    patch_chunk(client, auth, location, 0, b"p" * 512)
    rw.execute(
        "UPDATE upload_sessions SET expires_at = now() - interval '1 hour' WHERE id = %s", (sid,)
    )
    staging = Path("/srv/document-platform/staging/uploads")
    assert (staging / sid).is_file()
    proc = subprocess.run(
        ["python", "-m", "app.cli", "storage-cleanup"],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    status = upload_status(client, auth, sid)
    assert status["status"] == "expired"
    assert not (staging / sid).exists()
    assert not (staging / f"{sid}.info").exists()


def test_internal_endpoints_not_public(client: httpx.Client) -> None:
    for path in ("/internal/tus", "/readyz", "/healthz", "/metrics"):
        resp = client.get(path)
        assert resp.status_code == 404, path
    resp = client.post("/internal/tus", json={"Type": "pre-create", "Event": {}})
    assert resp.status_code == 404


def test_foreign_status_not_leaked(
    client: httpx.Client, auth: str, rw: psycopg.Connection, jwt_secret: str
) -> None:
    location = create_upload(client, auth, 1024)
    sid = upload_id(location)
    other = rw.execute(
        "INSERT INTO users (username, password_hash, role, password_changed_at) "
        "VALUES (%s, 'x', 'user', now() - interval '1 hour') RETURNING id",
        (f"foreign-{uuid.uuid4().hex[:8]}",),
    ).fetchone()[0]
    from app.auth.models import User
    from app.auth.service import JwtKeyring, mint_access_token

    other_user = User(id=other, username="f", password_hash="x", role="user", is_active=True)
    keyring = JwtKeyring(current_kid="v1", current_secret=jwt_secret)
    other_auth = f"Bearer {mint_access_token(other_user, keyring, ttl_minutes=30)}"
    resp = client.get(f"/api/v1/uploads/{sid}", headers={"Authorization": other_auth})
    assert resp.status_code == 404
