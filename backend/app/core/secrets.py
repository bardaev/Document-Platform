"""Secret file reading. Values are never logged or included in error messages."""

from __future__ import annotations

from pathlib import Path


class SecretError(Exception):
    """A required secret is missing or unreadable (message contains no values)."""


def read_secret_file(path: Path) -> str:
    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError as exc:
        raise SecretError(f"secret file not found: {path}") from exc
    except OSError as exc:
        raise SecretError(f"secret file unreadable: {path}") from exc
    if not value:
        raise SecretError(f"secret file is empty: {path}")
    return value
