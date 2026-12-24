"""Test-profile helper: security.clamav.mode=off (D-017; clamd arrives 20f).

Used by make test-tus-restarts (host mode has no DB fixture access).
"""

from __future__ import annotations

from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import create_sync_engine_from_settings, sync_session_factory

engine = create_sync_engine_from_settings(get_settings())
with sync_session_factory(engine)() as session:
    session.execute(
        text(
            "INSERT INTO settings (key, value) VALUES ('security.clamav.mode', '\"off\"'::jsonb) "
            "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value"
        )
    )
    session.commit()
engine.dispose()
print("security.clamav.mode=off (test profile)")
