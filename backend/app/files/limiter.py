"""Redis concurrent-download slots (SECURITY §9, architecture §11.4).

Sorted-set semaphore per user (`dl:<user_id>`): member=stream_id, score=lease
expiry. Acquire atomically drops expired leases, checks the cap and adds a
lease. Every yielded chunk heartbeats the lease; release removes it (idempotent
via Lease). Redis failures are fail-open with a warning (ephemeral limits may
reset), while the download itself remains authorized and audited.
"""

from __future__ import annotations

import logging
import time
import uuid

from redis import Redis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

_ACQUIRE_LUA = """
local now = tonumber(ARGV[1])
local expires = tonumber(ARGV[2])
local member = ARGV[3]
local limit = tonumber(ARGV[4])
local ttl = tonumber(ARGV[5])
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', now)
local count = redis.call('ZCARD', KEYS[1])
if count >= limit then
  local oldest = redis.call('ZRANGE', KEYS[1], 0, 0, 'WITHSCORES')
  local retry = 1
  if oldest[2] then
    retry = math.max(1, math.ceil(tonumber(oldest[2]) - now))
  end
  return {0, count, retry}
end
redis.call('ZADD', KEYS[1], expires, member)
redis.call('EXPIRE', KEYS[1], ttl)
return {1, count + 1, 0}
"""

_HEARTBEAT_LUA = """
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then
  redis.call('ZADD', KEYS[1], ARGV[2], ARGV[1])
  redis.call('EXPIRE', KEYS[1], ARGV[3])
  return 1
end
return 0
"""

_RELEASE_LUA = """
local removed = redis.call('ZREM', KEYS[1], ARGV[1])
if redis.call('ZCARD', KEYS[1]) == 0 then
  redis.call('DEL', KEYS[1])
end
return removed
"""


class DownloadLimitExceeded(Exception):
    def __init__(self, *, retry_after: int, limit: int, active: int) -> None:
        super().__init__("concurrent download limit exceeded")
        self.retry_after = max(1, retry_after)
        self.limit = limit
        self.active = active


class Lease:
    """One acquired download slot; release is idempotent (safe in finally + bg)."""

    def __init__(self, limiter: DownloadLimiter | None, key: str, member: str) -> None:
        self._limiter = limiter
        self._key = key
        self._member = member
        self._released = False

    def heartbeat(self) -> None:
        if not self._released and self._limiter is not None:
            self._limiter._heartbeat(self._key, self._member)

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._limiter is not None:
            self._limiter._release(self._key, self._member)


class DownloadLimiter:
    def __init__(self, client: Redis, *, lease_s: int = 120) -> None:
        self._client = client
        self._lease_s = max(1, lease_s)

    @staticmethod
    def _key(user_id: str) -> str:
        return f"dl:{user_id}"

    def acquire(self, user_id: str, max_slots: int) -> Lease:
        key = self._key(user_id)
        member = uuid.uuid4().hex
        now = time.time()
        expires = now + self._lease_s
        ttl = self._lease_s * 2
        limit = max(1, max_slots)
        try:
            result = self._client.eval(
                _ACQUIRE_LUA,
                1,
                key,
                str(now),
                str(expires),
                member,
                str(limit),
                str(ttl),
            )
        except RedisError:
            logger.warning("download limiter Redis unavailable; failing open")
            return Lease(None, key, member)
        if not isinstance(result, (list, tuple)) or len(result) < 3:
            logger.warning("download limiter returned malformed result; failing open")
            return Lease(None, key, member)
        allowed = int(result[0])
        active = int(result[1])
        retry = int(result[2])
        if not allowed:
            raise DownloadLimitExceeded(retry_after=retry, limit=limit, active=active)
        return Lease(self, key, member)

    def _heartbeat(self, key: str, member: str) -> None:
        now = time.time()
        try:
            self._client.eval(
                _HEARTBEAT_LUA,
                1,
                key,
                member,
                str(now + self._lease_s),
                str(self._lease_s * 2),
            )
        except RedisError:
            logger.warning("download limiter heartbeat failed (fail-open)")

    def _release(self, key: str, member: str) -> None:
        try:
            self._client.eval(_RELEASE_LUA, 1, key, member)
        except RedisError:
            logger.warning("download limiter release failed (fail-open)")
