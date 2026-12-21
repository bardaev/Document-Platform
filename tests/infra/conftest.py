"""Shared fixtures for stage-1 infrastructure tests (real Docker/compose)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
COMPOSE_DIR = REPO_ROOT / "deploy" / "compose"
SCRIPTS_DIR = REPO_ROOT / "deploy" / "scripts"
WORKER_IMAGE = "document-platform/worker:0.1.0"


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    result = subprocess.run(
        ["docker", "info"], capture_output=True, text=True, timeout=60, check=False
    )
    return result.returncode == 0


def compose_args(profile: str) -> list[str]:
    env_file = REPO_ROOT / ".env"
    if not env_file.exists():
        env_file = REPO_ROOT / ".env.example"
    args = [
        "docker",
        "compose",
        "--env-file",
        str(env_file),
        "-f",
        str(COMPOSE_DIR / "compose.yml"),
    ]
    if profile == "dev":
        args += ["-f", str(COMPOSE_DIR / "compose.dev.yml")]
    elif profile == "test":
        args += ["-f", str(COMPOSE_DIR / "compose.test.yml")]
    return args


def run(cmd: list[str], timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd, capture_output=True, text=True, timeout=timeout, check=False, cwd=REPO_ROOT
    )


@pytest.fixture(scope="session")
def require_docker() -> None:
    if not docker_available():
        pytest.skip("Docker daemon is not available in this environment — infra tests not executed")


@pytest.fixture(scope="session")
def dev_secrets(require_docker: None) -> None:
    """Idempotent local dev secrets (never committed)."""
    result = run(["bash", str(SCRIPTS_DIR / "secrets-init.sh")])
    assert result.returncode == 0, result.stderr
