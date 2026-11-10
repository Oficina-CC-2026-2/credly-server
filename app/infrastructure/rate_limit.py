"""Atomic Redis transitions shared by all API replicas."""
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
