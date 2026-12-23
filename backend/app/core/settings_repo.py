"""Read runtime settings from PostgreSQL (source of truth, DATABASE.md §3.16).

Falls back to the documented code default when a key is absent. Writes happen
only via admin API (stage 5+) or the idempotent seed; this module is read-only.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.settings_model import Setting


def get_setting(session: Session, key: str, default: Any) -> Any:
    value = session.execute(select(Setting.value).where(Setting.key == key)).scalar_one_or_none()
    return default if value is None else value
