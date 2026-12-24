"""Smoke test: real compose test-profile startup, healthchecks, port isolation.

Requires: Docker, built frontend/dist, dev secrets, prepared /tmp/dp-test-storage.
Run via `make test-infra` after `make build`. Skips with an explicit reason when
a prerequisite is missing (never reported as passed).
"""

from __future__ import annotations

import json
import socket
import ssl
import subprocess
import time
import urllib.error
import urllib.request
from collections.abc import Iterator
from pathlib import Path

import pytest

from .conftest import REPO_ROOT, SCRIPTS_DIR, compose_args, run

pytestmark = pytest.mark.smoke

STORAGE_TEST_ROOT = Path("/tmp/dp-test-storage")
SERVICES = {"caddy", "api", "tusd", "postgres", "redis"}  # tusd: stage 4 (D-044)


def _http(url: str, insecure: bool = False) -> tuple[int, dict[str, str], str]:
    context = ssl._create_unverified_context() if insecure else None
    try:
        with urllib.request.urlopen(url, timeout=10, context=context) as response:
            return response.status, dict(response.headers), response.read().decode()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read().decode()


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


@pytest.fixture(scope="module")
def stack(require_docker: None, dev_secrets: None) -> Iterator[list[str]]:
    if not (REPO_ROOT / "frontend" / "dist" / "index.html").exists():
        pytest.skip("frontend/dist missing — run 'make frontend-build' first (smoke not executed)")
    import os

    prepare = subprocess.run(
        [
            "bash",
            str(SCRIPTS_DIR / "prepare-storage.sh"),
            "--root",
            str(STORAGE_TEST_ROOT),
            "--no-user",
            "--uid",
            str(os.getuid()),
            "--gid",
            str(os.getgid()),
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert prepare.returncode == 0, prepare.stderr
    os.environ["DP_API_UID"] = str(os.getuid())
    os.environ["DP_API_GID"] = str(os.getgid())
    args = compose_args("test")
    up = run([*args, "up", "-d", "--build"], timeout=600)
    assert up.returncode == 0, up.stderr
    try:
        roles = run(["bash", str(SCRIPTS_DIR / "db-roles.sh"), *args], timeout=120)
        assert roles.returncode == 0, roles.stderr
        migrate = run(
            [*args, "run", "--rm", "api", "python", "-m", "app.cli", "migrate"], timeout=180
        )
        assert migrate.returncode == 0, migrate.stderr
        deadline = time.monotonic() + 240
        while time.monotonic() < deadline:
            ps = run([*args, "ps", "--format", "json"])
            states = {}
            for line in ps.stdout.splitlines():
                if line.strip():
                    entry = json.loads(line)
                    states[entry["Service"]] = (entry.get("State"), entry.get("Health"))
            if set(states) == SERVICES and all(
                state == "running" and health == "healthy" for state, health in states.values()
            ):
                break
            time.sleep(5)
        else:
            logs = run([*args, "logs", "--tail=50"], timeout=60)
            pytest.fail(f"services did not become healthy: {states}\n{logs.stdout}")
        yield args
    finally:
        run([*args, "down", "-v", "--remove-orphans"], timeout=180)


def test_all_services_healthy(stack: list[str]) -> None:
    ps = run([*stack, "ps", "--format", "json"])
    entries = [json.loads(line) for line in ps.stdout.splitlines() if line.strip()]
    assert {e["Service"] for e in entries} == SERVICES
    for entry in entries:
        assert entry["Health"] == "healthy", entry["Service"]


def test_spa_served_on_80_and_443_without_hsts(stack: list[str]) -> None:
    for url, insecure in (("http://127.0.0.1/", False), ("https://127.0.0.1/", True)):
        status, headers, body = _http(url, insecure=insecure)
        assert status == 200, url
        assert 'id="root"' in body
        assert headers.get("X-Content-Type-Options") == "nosniff"
        assert "Strict-Transport-Security" not in headers, "HSTS must be absent in dev/LAN mode"


def test_internal_endpoints_not_exposed_publicly(stack: list[str]) -> None:
    for path in ("/healthz", "/readyz", "/metrics", "/internal/tus"):
        status, _, _ = _http(f"http://127.0.0.1{path}")
        assert status == 404, path


def test_api_proxied_under_api_prefix_with_envelope(stack: list[str]) -> None:
    status, headers, body = _http("http://127.0.0.1/api/v1/no-such-endpoint")
    assert status == 404
    payload = json.loads(body)
    assert payload["error"]["code"] == "not_found"
    assert payload["error"]["request_id"] == headers.get("X-Request-Id")


def test_readyz_internal_ok(stack: list[str]) -> None:
    result = run(
        [
            *stack,
            "exec",
            "-T",
            "api",
            "python",
            "-c",
            "import urllib.request; "
            "r=urllib.request.urlopen('http://127.0.0.1:8000/readyz', timeout=5); "
            "print(r.status, r.read().decode())",
        ]
    )
    assert result.returncode == 0, result.stderr
    assert "200" in result.stdout
    assert '"status": "ok"' in result.stdout or '"status":"ok"' in result.stdout


def test_only_80_443_reachable_from_host(stack: list[str]) -> None:
    assert _port_open(80)
    assert _port_open(443)
    # PG/Redis default ports must be closed on the host.
    for port in (5432, 6379):
        assert not _port_open(port), f"internal port {port} is reachable from host"
    # 8000/8080 may be occupied by UNRELATED pre-existing host services.
    # Authoritative isolation check: our runtime publishers (test above) plus
    # verifying that any listener on these ports is not our API.
    for port in (8000, 8080):
        if _port_open(port):
            try:
                _, _, body = _http(f"http://127.0.0.1:{port}/readyz")
            except (urllib.error.URLError, OSError, TimeoutError):
                continue
            assert "pending_checks" not in body, f"our API is exposed on host port {port}"


def test_compose_publishers_only_caddy(stack: list[str]) -> None:
    ps = run([*stack, "ps", "--format", "json"])
    for line in ps.stdout.splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        publishers = entry.get("Publishers") or []
        if entry["Service"] == "caddy":
            assert {p["PublishedPort"] for p in publishers if p.get("PublishedPort")} == {80, 443}
        else:
            assert not [p for p in publishers if p.get("PublishedPort")], entry["Service"]
