from __future__ import annotations

from pathlib import Path

from app.core.storage_check import REQUIRED_DIRS, check_storage_dirs


def test_ok_when_all_dirs_present(tmp_path: Path) -> None:
    for rel in REQUIRED_DIRS:
        (tmp_path / rel).mkdir(parents=True)
    assert check_storage_dirs(tmp_path) == []


def test_missing_root_reported(tmp_path: Path) -> None:
    problems = check_storage_dirs(tmp_path / "absent")
    assert len(problems) == 1
    assert "storage root missing" in problems[0]


def test_missing_dir_reported(tmp_path: Path) -> None:
    for rel in REQUIRED_DIRS:
        (tmp_path / rel).mkdir(parents=True)
    (tmp_path / "objects").rmdir()
    problems = check_storage_dirs(tmp_path)
    assert any("objects" in problem for problem in problems)


def test_check_does_not_create_anything(tmp_path: Path) -> None:
    check_storage_dirs(tmp_path)
    assert list(tmp_path.iterdir()) == []
