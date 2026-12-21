"""PostgreSQL types not provided by SQLAlchemy core (pg_lsn)."""

from __future__ import annotations

from typing import Any

from sqlalchemy.types import UserDefinedType


class PG_LSN(UserDefinedType[str]):
    """PostgreSQL pg_lsn (WAL location), represented as 'X/Y' string."""

    cache_ok = True

    def get_col_spec(self, **kw: Any) -> str:
        return "PG_LSN"
