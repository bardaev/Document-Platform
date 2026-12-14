from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[1]


def test_invalid_config_fails_startup_with_clear_message() -> None:
    env = {**os.environ, "DP_LOG_LEVEL": "BOGUS"}
    result = subprocess.run(
        [sys.executable, "-c", "from app.main import app"],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode != 0
    assert "log_level" in result.stderr
    assert "BOGUS" in result.stderr


def test_valid_config_imports_app() -> None:
    env = {**os.environ, "DP_ENVIRONMENT": "test"}
    result = subprocess.run(
        [sys.executable, "-c", "from app.main import app; print(app.title)"],
        cwd=BACKEND_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    assert "Document Platform" in result.stdout
