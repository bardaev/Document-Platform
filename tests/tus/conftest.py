"""tus e2e fixtures.

Container mode (make test-tus / test-tus-load): client runs INSIDE the api
container against http://caddy (edge network, no host ports needed — CI-safe).
DB/FS assertions use the same env/secrets as tests/db.

Host mode (make test-tus-restarts, marker restart): client on the host against
http://localhost with published ports; token provided via DP_TUS_E2E_TOKEN.
"""

from __future__ import annotations

import base64
import os
import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import psycopg
import pytest

import app.models  # noqa: F401  (register full metadata)


def _secret(name: str) -> str:
    container = Path(f"/run/secrets/{name}")
    if container.is_file():
        return container.read_text().strip()
    repo = Path(__file__).resolve().parents[2] / "deploy" / "secrets" / name
    return repo.read_text().strip()


@pytest.fixture(scope="session", autouse=True)
def _clamav_off(rw: psycopg.Connection | None) -> None:
    # Test/dev profile only (D-017): clamd container arrives at stage 20f;
    # production required-mode fail-closed is verified by tests/db admission
    # tests. Without this, every creation is honestly rejected (503).
    if rw is not None:
        rw.execute(
            "INSERT INTO settings (key, value) VALUES ('security.clamav.mode', '\"off\"'::jsonb) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )


@pytest.fixture(scope="session")
def base_url() -> str:
    return os.environ.get("DP_TUS_E2E_BASE_URL", "http://caddy")


@pytest.fixture(scope="session")
def jwt_secret() -> str:
    return _secret("jwt_secret")


@pytest.fixture(scope="session")
def rw() -> Iterator[psycopg.Connection | None]:
    if not Path("/run/secrets/app_rw_password").is_file():
        yield None  # host mode: no direct DB access (internal network)
        return
    conn = psycopg.connect(
        host=os.environ.get("DP_DB_HOST", "postgres"),
        port=int(os.environ.get("DP_DB_PORT", "5432")),
        dbname=os.environ.get("DP_DB_NAME", "document_platform_test"),
        user="app_rw",
        password=_secret("app_rw_password"),
        autocommit=True,
    )
    yield conn
    conn.close()


@pytest.fixture
def user_id(rw: psycopg.Connection | None) -> str:
    if rw is None:
        pytest.skip("host mode uses the pre-bootstrapped admin")
    row = rw.execute(
        "INSERT INTO users (username, password_hash, role, password_changed_at) "
        "VALUES (%s, '$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$hash', 'user', "
        "now() - interval '1 hour') RETURNING id",
        (f"tus-{uuid.uuid4().hex[:8]}",),
    ).fetchone()
    return str(row[0])


@pytest.fixture
def auth(rw: psycopg.Connection | None, user_id: str, jwt_secret: str) -> str:
    from app.auth.models import User
    from app.auth.service import JwtKeyring, mint_access_token

    role = "user"
    if rw is not None:
        row = rw.execute("SELECT role FROM users WHERE id = %s", (user_id,)).fetchone()
        role = row[0]
    user = User(id=uuid.UUID(user_id), username="u", password_hash="x", role=role, is_active=True)
    keyring = JwtKeyring(current_kid="v1", current_secret=jwt_secret)
    return f"Bearer {mint_access_token(user, keyring, ttl_minutes=60)}"


@pytest.fixture
def client(base_url: str) -> Iterator[httpx.Client]:
    with httpx.Client(base_url=base_url, timeout=300.0) as c:
        yield c


def tus_headers(auth: str, extra: dict | None = None) -> dict:
    headers = {"Tus-Resumable": "1.0.0", "Authorization": auth}
    if extra:
        headers.update(extra)
    return headers


def metadata_header(filename: str, filetype: str = "bin") -> str:
    pairs = [
        f"filename {base64.b64encode(filename.encode()).decode()}",
        f"filetype {base64.b64encode(filetype.encode()).decode()}",
    ]
    return ",".join(pairs)


def create_upload(client: httpx.Client, auth: str, size: int, filename: str = "e2e.bin") -> str:
    resp = client.post(
        "/files/tus/",
        headers=tus_headers(
            auth,
            {"Upload-Length": str(size), "Upload-Metadata": metadata_header(filename)},
        ),
    )
    assert resp.status_code == 201, resp.text
    return resp.headers["Location"]


def upload_id(location: str) -> str:
    return location.rstrip("/").rsplit("/", 1)[-1]


def patch_chunk(
    client: httpx.Client, auth: str, location: str, offset: int, data: bytes
) -> httpx.Response:
    return client.patch(
        location,
        headers=tus_headers(
            auth,
            {"Upload-Offset": str(offset), "Content-Type": "application/offset+octet-stream"},
        ),
        content=data,
    )


def head_offset(client: httpx.Client, auth: str, location: str) -> int:
    resp = client.head(location, headers=tus_headers(auth))
    assert resp.status_code == 200, resp.text
    return int(resp.headers["Upload-Offset"])


def upload_status(client: httpx.Client, auth: str, sid: str) -> dict:
    resp = client.get(f"/api/v1/uploads/{sid}", headers={"Authorization": auth})
    assert resp.status_code == 200, resp.text
    return resp.json()
