"""Host-side restart resilience (stage 4): real tusd/API restarts mid-upload.

Run by `make test-tus-restarts` (normal test profile WITH published ports;
local only — CI runners occupy 80/443). Token comes from DP_TUS_E2E_TOKEN
(minted by the Makefile target for the bootstrapped admin).
"""

from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

import httpx
import pytest

from .conftest import create_upload, head_offset, patch_chunk, upload_id, upload_status

pytestmark = pytest.mark.restart

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE = [
    "docker",
    "compose",
    "--env-file",
    ".env",
    "-f",
    "deploy/compose/compose.yml",
    "-f",
    "deploy/compose/compose.test.yml",
    "-f",
    "deploy/compose/compose.tus.yml",
]
MIB = 1024 * 1024


@pytest.fixture(scope="module")
def auth() -> str:
    token = os.environ.get("DP_TUS_E2E_TOKEN")
    assert token, "DP_TUS_E2E_TOKEN must be set by make test-tus-restarts"
    return f"Bearer {token}"


def _restart(service: str) -> None:
    env = dict(os.environ)
    env.setdefault("DP_API_UID", str(os.getuid()))
    env.setdefault("DP_API_GID", str(os.getgid()))
    subprocess.run([*COMPOSE, "restart", service], cwd=REPO_ROOT, env=env, check=True, timeout=180)


def _wait_http(client: httpx.Client, auth: str, location: str, timeout_s: float = 90) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            resp = client.head(location, headers={"Tus-Resumable": "1.0.0", "Authorization": auth})
            if resp.status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise AssertionError(f"service did not recover within {timeout_s}s")


def test_tusd_restart_mid_upload_resume(client: httpx.Client, auth: str) -> None:
    size = 2 * MIB
    location = create_upload(client, auth, size, "restart-tusd.bin")
    sid = upload_id(location)
    assert patch_chunk(client, auth, location, 0, b"r" * MIB).status_code == 204
    _restart("tusd")
    _wait_http(client, auth, location)
    assert head_offset(client, auth, location) == MIB  # offset survived restart
    resp = patch_chunk(client, auth, location, MIB, b"s" * MIB)
    assert resp.status_code == 204
    status = upload_status(client, auth, sid)
    assert status["status"] == "finished"
    assert status["offset"] == size


def test_api_restart_mid_upload_resume(client: httpx.Client, auth: str) -> None:
    size = 2 * MIB
    location = create_upload(client, auth, size, "restart-api.bin")
    sid = upload_id(location)
    assert patch_chunk(client, auth, location, 0, b"t" * MIB).status_code == 204
    _restart("api")
    # Status API recovers (DB reconnect); tusd kept the bytes.
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            upload_status(client, auth, sid)
            break
        except (httpx.HTTPError, AssertionError):
            time.sleep(1)
    else:
        raise AssertionError("api did not recover within 90s")
    assert head_offset(client, auth, location) == MIB
    resp = patch_chunk(client, auth, location, MIB, b"u" * MIB)
    assert resp.status_code == 204  # pre-finish hook reached the restarted API
    status = upload_status(client, auth, sid)
    assert status["status"] == "finished"
    assert status["file_id"] is not None


def test_finished_upload_replay_after_restart(client: httpx.Client, auth: str) -> None:
    size = MIB
    location = create_upload(client, auth, size, "replay.bin")
    sid = upload_id(location)
    assert patch_chunk(client, auth, location, 0, b"v" * size).status_code == 204
    first = upload_status(client, auth, sid)
    assert first["status"] == "finished"
    _restart("tusd")
    _wait_http(client, auth, location)
    # PATCH at the final offset must never cause a duplicate publication:
    # tusd answers 204 (idempotent no-op for a completed upload) or 409;
    # either way the published file stays single and unchanged.
    resp = patch_chunk(client, auth, location, size, b"w" * 16)
    assert resp.status_code in (204, 409)
    second = upload_status(client, auth, sid)
    assert second["file_id"] == first["file_id"]
    assert second["status"] == "finished"
