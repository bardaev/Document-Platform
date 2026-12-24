"""WsTicketStore logic against a minimal in-memory async Redis fake.

Real Redis (GETDEL, TTL, concurrency, NX) is covered by tests/db.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.auth.ws_ticket import WsTicketStore, WsTicketUnavailable


class _FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, str] = {}
        self.fail = False

    async def set(
        self, key: str, value: str, *, ex: int | None = None, nx: bool = False
    ) -> bool | None:
        if self.fail:
            raise RedisConnectionError("down")
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    async def getdel(self, key: str) -> str | None:
        if self.fail:
            raise RedisConnectionError("down")
        return self.data.pop(key, None)


def test_issue_stores_only_hash_key_and_minimal_context() -> None:
    fake = _FakeRedis()
    store = WsTicketStore(fake, ttl_s=30)  # type: ignore[arg-type]
    user_id = uuid.uuid4()
    ticket = asyncio.run(store.issue(user_id, "user"))
    assert len(ticket) >= 43
    assert len(fake.data) == 1
    (key, value) = next(iter(fake.data.items()))
    assert key.startswith("ticket:")
    assert ticket not in key  # only the SHA-256 hash is part of the key
    assert str(user_id) in value and "user" in value

    ctx = asyncio.run(store.redeem(ticket))
    assert ctx is not None and ctx.user_id == user_id and ctx.role == "user"
    assert fake.data == {}
    # One-time: the second redemption finds nothing.
    assert asyncio.run(store.redeem(ticket)) is None


def test_nx_refuses_to_overwrite_existing_ticket() -> None:
    fake = _FakeRedis()
    fixed = "fixed-ticket-value-for-nx-test-01234567890123"
    store = WsTicketStore(fake, ttl_s=30, token_factory=lambda: fixed)  # type: ignore[arg-type]
    first_user = uuid.uuid4()
    second_user = uuid.uuid4()
    asyncio.run(store.issue(first_user, "user"))
    with pytest.raises(WsTicketUnavailable):
        asyncio.run(store.issue(second_user, "admin"))
    # The original ticket was NOT overwritten (SET NX).
    ctx = asyncio.run(store.redeem(fixed))
    assert ctx is not None and ctx.user_id == first_user and ctx.role == "user"


def test_redis_failure_is_fail_closed() -> None:
    fake = _FakeRedis()
    store = WsTicketStore(fake, ttl_s=30)  # type: ignore[arg-type]
    fake.fail = True
    with pytest.raises(WsTicketUnavailable):
        asyncio.run(store.issue(uuid.uuid4(), "user"))
    with pytest.raises(WsTicketUnavailable):
        asyncio.run(store.redeem("some-ticket"))
