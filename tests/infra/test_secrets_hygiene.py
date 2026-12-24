"""Secrets hygiene: .gitignore coverage, tracked files, gitleaks scan."""

from __future__ import annotations

import re
import subprocess

import pytest

from .conftest import REPO_ROOT, run


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, timeout=60, check=False, cwd=REPO_ROOT
    )


@pytest.mark.parametrize(
    "path",
    [
        ".env",
        ".env.local",
        "deploy/secrets/pg_password",
        "deploy/secrets/redis_password",
        "deploy/secrets/app.env",
        "backend/.venv/pyvenv.cfg",
        "frontend/node_modules/x",
        "frontend/dist/index.html",
        "server.key",
        "cert.pem",
    ],
)
def test_gitignore_excludes_sensitive_paths(path: str) -> None:
    result = git("check-ignore", "-q", path)
    assert result.returncode == 0, f"{path} is NOT gitignored"


def test_example_files_are_tracked() -> None:
    for path in (".env.example", "deploy/secrets/app.env.example", "deploy/secrets/README.md"):
        result = git("check-ignore", "-q", path)
        assert result.returncode == 1, f"{path} must stay tracked"


def test_no_secret_files_tracked() -> None:
    tracked = git("ls-files").stdout.splitlines()
    for path in tracked:
        if path.startswith("deploy/secrets/"):
            assert path.endswith(".example") or path.endswith("README.md"), path
        assert not re.search(r"\.(pem|key|p12|pfx)$", path), path
        assert not re.match(r"^\.env$", path), path


def test_env_example_contains_only_placeholders() -> None:
    text = (REPO_ROOT / ".env.example").read_text()
    assert "DP_STORAGE_ROOT" in text
    for line in text.splitlines():
        if line.startswith("#") or "=" not in line:
            continue
        value = line.split("=", 1)[1]
        assert len(value) < 64, f"suspiciously long value in .env.example: {line}"
        assert not re.match(r"^[A-Za-z0-9+/]{40,}={0,2}$", value), f"secret-looking: {line}"


def test_gitleaks_scan(require_docker: None) -> None:
    image = (
        "zricethezav/gitleaks:v8.30.1"
        "@sha256:b109bc5f8f76a38196a3e413704fc5b9e3c32360bce4e4b603bd6f45b3721dbb"
    )
    result = run(
        [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{REPO_ROOT}:/repo:ro",
            image,
            "detect",
            "--source=/repo",
            "--config=/repo/.gitleaks.toml",
            "--no-banner",
            "--redact",
            "--exit-code=1",
        ],
        timeout=300,
    )
    assert result.returncode == 0, f"gitleaks found leaks:\n{result.stdout}\n{result.stderr}"
