"""WS-ticket store against REAL Redis 7.4 (stage 5.1, D-045, SECURITY §8).

Covers: GETDEL support/version, issue/consume-once, TTL expiry, concurrent
consume single winner, NX collision, Redis outage -> fail-closed 503.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import uuid
from pathlib import Path

import httpx
import psycopg
import pytest
from redis.asyncio import Redis

from app.auth.ws_ticket import WsTicketStore, WsTicketUnavailable

from .test_auth_api import _client, _login

_P1 = "Correct-Horse-"
_P2 = "Battery-42"
_TEST_PASSWORD = _P1 + _P2


@pytest.fixture
def account(rw: psycopg.Connection) -> dict[str, str]:
    from app.auth.passwords import hash_password

    user_id = str(uuid.uuid4())
    username = f"ws-{uuid.uuid4().hex[:6]}"
    rw.execute(
        "INSERT INTO users (id, username, password_hash, role) VALUES (%s, %s, %s, 'user')",
        (user_id, username, hash_password(_TEST_PASSWORD)),
    )
    return {"id": user_id, "username": username, "password": _TEST_PASSWORD}


def _redis_cfg() -> tuple[str, int, str]:
    host = os.environ.get("DP_REDIS_HOST", "redis")
    port = int(os.environ.get("DP_REDIS_PORT", "6379"))
    password_file = os.environ.get("DP_REDIS_PASSWORD_FILE", "/run/secrets/redis_password")
    return host, port, Path(password_file).read_text().strip()


def _new_redis_client() -> Redis:
    host, port, password = _redis_cfg()
    return Redis(
        host=host,
        port=port,
        password=password,
        decode_responses=True,
        socket_timeout=2.0,
        socket_connect_timeout=2.0,
    )


def _redis_run(fn) -> object:  # type: ignore[no-untyped-def]
    """Run an async call with a FRESH client in the same event loop.

    redis.asyncio clients are bound to the loop their connections were made
    on: each asyncio.run() gets its own client to avoid closed-loop reuse.
    """

    async def runner() -> object:
        client = _new_redis_client()
        try:
            return await fn(client)
        finally:
            await client.aclose()

    return asyncio.run(runner())


@pytest.fixture(autouse=True)
def _flush_redis() -> object:
    async def flush(client: Redis) -> None:
        await client.flushdb()

    _redis_run(flush)
    yield
    _redis_run(flush)


@pytest.fixture
def ticket_app() -> object:
    """auth_app with a REAL Redis-backed WsTicketStore attached."""
    from app.auth.service import load_jwt_keyring
    from app.core.config import get_settings
    from app.core.db import create_sync_engine_from_settings, sync_session_factory
    from app.main import create_app

    settings = get_settings()
    application = create_app(settings)
    engine = create_sync_engine_from_settings(settings)
    factory = sync_session_factory(engine)
    client = _new_redis_client()
    application.state.sync_session_factory = factory
    application.state.jwt_keyring = load_jwt_keyring(settings)
    application.state.settings = settings
    application.state.ws_ticket_store = WsTicketStore(client, ttl_s=settings.auth_ws_ticket_ttl_s)
    yield application
    asyncio.run(client.aclose())
    engine.dispose()


def test_redis_supports_getdel_and_version() -> None:
    async def check() -> str:
        client = _new_redis_client()
        try:
            info = await client.info("server")
            version = str(info.get("redis_version", "0.0"))
            assert tuple(int(p) for p in version.split(".")[:2]) >= (6, 2)
            await client.set("probe:getdel", "value", ex=5)
            assert await client.getdel("probe:getdel") == "value"
            assert await client.getdel("probe:getdel") is None
            return version
        finally:
            await client.aclose()

    assert asyncio.run(check())


def test_ws_ticket_issue_ttl_and_single_consume(
    ticket_app: object,
    account: dict[str, str],  # noqa: F811
) -> None:
    async def scenario() -> dict[str, object]:
        async with _client(ticket_app) as client:
            login = await _login(client, account["username"], account["password"])
            token = login.json()["access_token"]
            resp = await client.post(
                "/api/v1/auth/ws-ticket", headers={"Authorization": f"Bearer {token}"}
            )
            assert resp.status_code == 200
            body = resp.json()
            assert set(body) == {"ticket", "expires_in"}
            assert body["expires_in"] == 30
            ticket = body["ticket"]
            assert len(ticket) >= 43
            redis = _new_redis_client()
            try:
                key = "ticket:" + hashlib.sha256(ticket.encode()).hexdigest()
                assert ticket not in key
                raw = await redis.get(key)
                assert raw is not None
                value = json.loads(raw)
                assert value == {"user_id": account["id"], "role": "user"}
                ttl = await redis.ttl(key)
                assert 0 < ttl <= 30
            finally:
                await redis.aclose()
            store: WsTicketStore = ticket_app.state.ws_ticket_store  # type: ignore[attr-defined]
            ctx = await store.redeem(ticket)
            assert ctx is not None
            assert str(ctx.user_id) == account["id"] and ctx.role == "user"
            assert await store.redeem(ticket) is None  # one-time
            await store.aclose()  # close within this event loop (test-only client)
            return {"ticket": ticket}

    out = asyncio.run(scenario())

    # Nothing left in Redis for that ticket hash.
    async def ensure_gone() -> None:
        redis = _new_redis_client()
        try:
            assert (
                await redis.get("ticket:" + hashlib.sha256(str(out["ticket"]).encode()).hexdigest())
                is None
            )
        finally:
            await redis.aclose()

    asyncio.run(ensure_gone())


def test_ws_ticket_ttl_expiry() -> None:
    async def scenario() -> None:
        redis = _new_redis_client()
        try:
            store = WsTicketStore(redis, ttl_s=1)
            ticket = await store.issue(uuid.uuid4(), "user")
            key = "ticket:" + hashlib.sha256(ticket.encode()).hexdigest()
            assert 0 < await redis.ttl(key) <= 1
            await asyncio.sleep(1.4)
            assert await store.redeem(ticket) is None  # expired
        finally:
            await redis.aclose()

    asyncio.run(scenario())


def test_ws_ticket_concurrent_consume_single_winner() -> None:
    async def scenario() -> None:
        redis = _new_redis_client()
        try:
            user_id = uuid.uuid4()
            store = WsTicketStore(redis, ttl_s=30)
            ticket = await store.issue(user_id, "admin")
            results = await asyncio.gather(*[store.redeem(ticket) for _ in range(5)])
            winners = [r for r in results if r is not None]
            assert len(winners) == 1
            assert winners[0].user_id == user_id and winners[0].role == "admin"
        finally:
            await redis.aclose()

    asyncio.run(scenario())


def test_ws_ticket_nx_collision_on_real_redis() -> None:
    async def scenario() -> None:
        redis = _new_redis_client()
        try:
            fixed = "fixed-ticket-0123456789-0123456789-0123456789"
            store = WsTicketStore(redis, ttl_s=30, token_factory=lambda: fixed)
            first_user = uuid.uuid4()
            await store.issue(first_user, "user")
            with pytest.raises(WsTicketUnavailable):
                await store.issue(uuid.uuid4(), "admin")
            ctx = await store.redeem(fixed)
            assert ctx is not None and ctx.user_id == first_user  # not overwritten
        finally:
            await redis.aclose()

    asyncio.run(scenario())


def test_ws_ticket_auth_and_api_key_rejected(
    ticket_app: object,
    account: dict[str, str],
    rw: psycopg.Connection,  # noqa: F811
) -> None:
    api_key = "dpk_" + "q" * 43
    rw.execute(
        "INSERT INTO api_keys (user_id, name, key_prefix, key_hash, scopes) "
        "VALUES (%s, 'k', %s, %s, ARRAY['files:read'])",
        (account["id"], api_key[:12], hashlib.sha256(api_key.encode()).hexdigest()),
    )

    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        async with _client(ticket_app) as client:
            anon = await client.post("/api/v1/auth/ws-ticket")
            with_key = await client.post(
                "/api/v1/auth/ws-ticket", headers={"Authorization": f"ApiKey {api_key}"}
            )
            return anon, with_key

    anon, with_key = asyncio.run(scenario())
    assert anon.status_code == 401
    assert with_key.status_code == 403


def test_redis_unavailable_fail_closed_503(
    ticket_app: object,
    account: dict[str, str],  # noqa: F811
) -> None:
    async def scenario() -> tuple[httpx.Response, httpx.Response]:
        async with _client(ticket_app) as client:
            login = await _login(client, account["username"], account["password"])
            token = login.json()["access_token"]
            headers = {"Authorization": f"Bearer {token}"}
            # Store configured but Redis unreachable (closed port, tiny timeout).
            dead_client = Redis(
                host="127.0.0.1",
                port=1,
                decode_responses=True,
                socket_timeout=0.2,
                socket_connect_timeout=0.2,
            )
            ticket_app.state.ws_ticket_store = WsTicketStore(dead_client, ttl_s=30)  # type: ignore[attr-defined]
            try:
                unavailable = await client.post("/api/v1/auth/ws-ticket", headers=headers)
            finally:
                await dead_client.aclose()
            ticket_app.state.ws_ticket_store = None  # type: ignore[attr-defined]
            unconfigured = await client.post("/api/v1/auth/ws-ticket", headers=headers)
            return unavailable, unconfigured

    unavailable, unconfigured = asyncio.run(scenario())
    for resp in (unavailable, unconfigured):
        assert resp.status_code == 503
        assert resp.json()["error"]["code"] == "service_unavailable"


def test_redis_down_store_raises_unavailable() -> None:
    async def scenario() -> None:
        dead = Redis(
            host="127.0.0.1",
            port=1,
            decode_responses=True,
            socket_timeout=0.2,
            socket_connect_timeout=0.2,
        )
        try:
            store = WsTicketStore(dead, ttl_s=30)
            with pytest.raises(WsTicketUnavailable):
                await store.issue(uuid.uuid4(), "user")
            with pytest.raises(WsTicketUnavailable):
                await store.redeem("whatever-ticket-value-012345678901234567890123")
        finally:
            await dead.aclose()

    asyncio.run(scenario())
