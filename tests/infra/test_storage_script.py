"""prepare-storage.sh in a safe temporary directory (no system changes)."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .conftest import REPO_ROOT, SCRIPTS_DIR

SCRIPT = SCRIPTS_DIR / "prepare-storage.sh"
EXPECTED_DIRS = {
    "staging/uploads": "750",
    "objects": "750",
    "quarantine": "750",
    "trash": "750",
    "metadata": "750",
    "work": "750",
    "backups": "700",
    "logs": "750",
}


def run_script(root: Path, *extra: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            "bash",
            str(SCRIPT),
            "--root",
            str(root),
            "--no-user",
            "--uid",
            str(os.getuid()),
            "--gid",
            str(os.getgid()),
            *extra,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_creates_directories_with_permissions(tmp_path: Path) -> None:
    root = tmp_path / "storage"
    result = run_script(root)
    assert result.returncode == 0, result.stderr
    for rel, mode in EXPECTED_DIRS.items():
        path = root / rel
        assert path.is_dir(), rel
        assert oct(path.stat().st_mode)[-3:] == mode, rel
    assert oct(root.stat().st_mode)[-3:] == "750"


def test_rerun_is_idempotent(tmp_path: Path) -> None:
    root = tmp_path / "storage"
    assert run_script(root).returncode == 0
    marker = root / "objects" / "user-file.bin"
    marker.write_bytes(b"precious")
    result = run_script(root)
    assert result.returncode == 0, result.stderr
    assert marker.read_bytes() == b"precious", "existing content must not be touched"


def test_dry_run_changes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "storage"
    result = run_script(root, "--dry-run")
    assert result.returncode == 0, result.stderr
    assert "DRY-RUN" in result.stdout
    assert not root.exists()


def test_non_directory_conflict_reported_not_modified(tmp_path: Path) -> None:
    root = tmp_path / "storage"
    root.mkdir()
    (root / "objects").write_text("not a directory")
    result = run_script(root)
    assert result.returncode == 2
    assert "MISMATCH" in result.stdout
    assert (root / "objects").read_text() == "not a directory"


def test_wrong_permissions_fixed_when_owner_matches(tmp_path: Path) -> None:
    root = tmp_path / "storage"
    assert run_script(root).returncode == 0
    (root / "objects").chmod(0o777)
    result = run_script(root)
    assert result.returncode == 0
    assert oct((root / "objects").stat().st_mode)[-3:] == "750"


def test_requires_root_for_system_install(tmp_path: Path) -> None:
    if os.getuid() == 0:
        import pytest

        pytest.skip("running as root — privilege-refusal path not testable here")
    result = subprocess.run(
        ["bash", str(SCRIPT), "--root", str(tmp_path / "s")],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 1
    assert "root" in result.stderr


def test_help_and_bad_option(tmp_path: Path) -> None:
    help_result = subprocess.run(
        ["bash", str(SCRIPT), "--help"], capture_output=True, text=True, timeout=30, check=False
    )
    assert help_result.returncode == 0
    assert "Usage" in help_result.stdout
    bad = run_script(tmp_path / "s", "--bogus")
    assert bad.returncode == 1


def test_default_root_is_srv() -> None:
    text = SCRIPT.read_text()
    assert 'ROOT="/srv/document-platform"' in text
    assert str(REPO_ROOT) in str(SCRIPT)
