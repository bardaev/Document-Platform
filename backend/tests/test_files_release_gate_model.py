from __future__ import annotations

from sqlalchemy import Boolean, DateTime

from app.files.models import File


def test_file_release_gate_columns_in_model() -> None:
    table = File.__table__
    infected_at = table.c.infected_at
    verified = table.c.scan_history_verified

    assert isinstance(infected_at.type, DateTime)
    assert infected_at.type.timezone is True
    assert infected_at.nullable is True

    assert isinstance(verified.type, Boolean)
    assert verified.nullable is False
    assert verified.default is not None and verified.default.arg is True
    assert verified.server_default is not None
    assert str(verified.server_default.arg) == "true"
