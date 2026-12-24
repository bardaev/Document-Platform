"""Append-only audit writer (DATABASE.md §3.13).

app_rw has INSERT only; UPDATE/DELETE are denied at the DB grants level.
The full Audit Manager query service arrives with auth (stage 5+).
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.audit.models import AuditLog


def record(
    session: Session,
    *,
    actor_type: str,
    action: str,
    actor_id: uuid.UUID | None = None,
    target_type: str | None = None,
    target_id: uuid.UUID | None = None,
    result: str = "success",
    payload: dict[str, Any] | None = None,
    request_id: uuid.UUID | None = None,
    ip: str | None = None,
    user_agent: str | None = None,
) -> AuditLog:
    entry = AuditLog(
        actor_type=actor_type,
        action=action,
        actor_id=actor_id,
        target_type=target_type,
        target_id=target_id,
        result=result,
        payload=payload or {},
        request_id=request_id,
        ip=ip,
        user_agent=user_agent,
    )
    session.add(entry)
    return entry
