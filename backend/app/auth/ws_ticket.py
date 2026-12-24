"""One-time WebSocket/SSE tickets in Redis (D-045, SECURITY.md §8).

Isolated store — ONLY WS tickets live here (no general Redis manager).
The raw 256-bit ticket is returned to the caller once; Redis holds only its
SHA-256 as part of the key (`ticket:<sha256>`) and a minimal context value
(user_id, role). Issuance is `SET .. EX <ttl> NX`; redemption is the atomic
`GETDEL`, so a ticket can be consumed at most once even under concurrency.
Any Redis failure is fail-closed (WsTicketUnavailable -> API 503).
"""

from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import RedisError

TICKET_BYTES = 32  # 256-bit entropy -> 43 url-safe chars
MAX_TICKET_LEN = 256


class WsTicketUnavailable(Exception):
    """Redis/ticket store failure — the API maps this to 503 service_unavailable."""


@dataclass(frozen=True)
class WsTicketContext:
    user_id: uuid.UUID
    role: str


class WsTicketStore:
    def __init__(
        self,
        client: Redis,
        *,
        ttl_s: int = 30,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        self._client = client
        self._ttl_s = ttl_s
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(TICKET_BYTES))

    @staticmethod
    def _key(ticket: str) -> str:
        return "ticket:" + hashlib.sha256(ticket.encode("utf-8")).hexdigest()

    async def aclose(self) -> None:
        """Close the underlying Redis client (owned by the app lifespan in prod)."""
        await self._client.aclose()

    async def issue(self, user_id: uuid.UUID, role: str) -> str:
        """Create a one-time ticket; raises WsTicketUnavailable on failure."""
        ticket = self._token_factory()
        value = json.dumps({"user_id": str(user_id), "role": role})
        try:
            stored = await self._client.set(self._key(ticket), value, ex=self._ttl_s, nx=True)
        except RedisError:
            raise WsTicketUnavailable("ticket store unavailable") from None
        if not stored:
            # NX refused: token collision (256-bit entropy makes this theoretical).
            raise WsTicketUnavailable("ticket collision")
        return ticket

    async def redeem(self, ticket: str | None) -> WsTicketContext | None:
        """Atomically consume a ticket (GETDEL). None if missing/expired/used."""
        if not ticket or len(ticket) > MAX_TICKET_LEN:
            return None
        try:
            raw = await self._client.getdel(self._key(ticket))
        except RedisError:
            raise WsTicketUnavailable("ticket store unavailable") from None
        if raw is None:
            return None
        try:
            data = json.loads(raw)
            return WsTicketContext(user_id=uuid.UUID(str(data["user_id"])), role=str(data["role"]))
        except (ValueError, KeyError, TypeError):
            return None
