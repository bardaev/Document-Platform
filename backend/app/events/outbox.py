"""Outbox writer: domain event rows in the SAME transaction as the change.

D-002 invariant. The Redis relay / Event Manager consumers arrive at stage 7;
until then rows stay pending (published_at NULL) — app_rw has INSERT on events
and column-level UPDATE(published_at) reserved for the future relay.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.events.models import Event


def emit(
    session: Session,
    *,
    type: str,
    aggregate_type: str,
    aggregate_id: uuid.UUID | None = None,
    user_id: uuid.UUID | None = None,
    payload: dict[str, Any] | None = None,
    schema_version: int = 1,
) -> Event:
    event = Event(
        type=type,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        user_id=user_id,
        payload=payload or {},
        schema_version=schema_version,
    )
    session.add(event)
    return event
