"""Atomic Redis transitions shared by all API replicas."""
from hashlib import sha256
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.application.auth import AuthUnavailable

_SCRIPT = """
local blocked = redis.call('TTL', KEYS[2])
if blocked >= 0 then return math.max(blocked, 1) end
if ARGV[1] == 'success' then
    redis.call('DEL', KEYS[1])
elseif ARGV[1] == 'failure' then
    local count = redis.call('INCR', KEYS[1])
    if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[3]) end
    if count >= tonumber(ARGV[2]) then
        redis.call('SET', KEYS[2], '1', 'EX', ARGV[3])
        redis.call('DEL', KEYS[1])
    end
end
return 0
"""

_WINDOW_SCRIPT = """
local ttl = redis.call('TTL', KEYS[1])
if ttl >= 0 then
    local count = tonumber(redis.call('GET', KEYS[1]) or '0')
    if count >= tonumber(ARGV[1]) then return math.max(ttl, 1) end
end
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[2]) end
if count > tonumber(ARGV[1]) then
    return math.max(redis.call('TTL', KEYS[1]), 1)
end
return 0
"""


class LoginRateLimiter:
    def __init__(self, redis: Redis, attempts: int = 5, window_seconds: int = 900):
        self.redis = redis
        self.attempts = attempts
        self.window_seconds = window_seconds

    async def transition(self, ip: str, event: str = "check") -> int:
        # Hash tag keeps both keys in one slot when using Redis Cluster.
        prefix = f"auth:login:{{{ip}}}"
        try:
            return int(await self.redis.eval(
                _SCRIPT, 2, f"{prefix}:failures", f"{prefix}:blocked",
                event, self.attempts, self.window_seconds,
            ))
        except RedisError:
            raise AuthUnavailable() from None

    async def check(
        self, key: str, *, namespace: str, attempts: int, window_seconds: int,
    ) -> int:
        """Return zero when allowed, otherwise the remaining block seconds.

        The key is hashed so e-mail addresses and other request identifiers never
        become visible in Redis key listings.  This is the same atomic Redis
        pattern used by login, but with independent namespaces/windows.
        """
        digest = sha256(key.encode("utf-8")).hexdigest()
        redis_key = f"{namespace}:{{{digest}}}"
        try:
            return int(await self.redis.eval(
                _WINDOW_SCRIPT, 1, redis_key, attempts, window_seconds,
            ))
        except RedisError:
            raise AuthUnavailable() from None
