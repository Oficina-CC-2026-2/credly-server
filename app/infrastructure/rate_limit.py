"""Atomic Redis transitions shared by all API replicas."""
from hashlib import sha256
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.application.auth import AuthUnavailable

# Bloqueio por IP. Só falhas contam: um login bem-sucedido não limpa o contador, porque as
# falhas do IP podem ser de outras contas (quem acerta a própria senha não prova nada
# sobre as tentativas feitas contra as demais).
_SCRIPT = """
local blocked = redis.call('TTL', KEYS[2])
if blocked >= 0 then return math.max(blocked, 1) end
if ARGV[1] == 'failure' then
    local count = redis.call('INCR', KEYS[1])
    if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[3]) end
    if count >= tonumber(ARGV[2]) then
        redis.call('SET', KEYS[2], '1', 'EX', ARGV[3])
        redis.call('DEL', KEYS[1])
    end
end
return 0
"""

# Bloqueio por conta (e-mail + tenant), somando as falhas de todos os IPs. Ao atingir o
# limite, a conta fica bloqueada por um tempo que dobra a cada nova falha (backoff) até o teto;
# o contador sobrevive ao bloqueio para que a escalada não recomece do zero. Falhas feitas
# durante o bloqueio não chegam aqui (o login consulta antes de verificar a senha), então
# insistir não prolonga o bloqueio. Só a senha correta (`success`) zera as falhas.
_ACCOUNT_SCRIPT = """
if ARGV[1] == 'success' then
    redis.call('DEL', KEYS[1])
    return 0
end
local blocked = redis.call('TTL', KEYS[2])
if blocked >= 0 then return math.max(blocked, 1) end
if ARGV[1] ~= 'failure' then return 0 end
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[3]) end
if count < tonumber(ARGV[2]) then return 0 end
local exponent = math.min(count - tonumber(ARGV[2]), 20)
local backoff = math.floor(math.min(tonumber(ARGV[4]) * (2 ^ exponent), tonumber(ARGV[5])))
redis.call('SET', KEYS[2], '1', 'EX', backoff)
local keep = tonumber(ARGV[3]) + backoff
if redis.call('TTL', KEYS[1]) < keep then redis.call('EXPIRE', KEYS[1], keep) end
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
    def __init__(
        self,
        redis: Redis,
        attempts: int = 5,
        window_seconds: int = 900,
        account_attempts: int = 10,
        account_window_seconds: int = 900,
        account_backoff_seconds: int = 30,
        account_max_backoff_seconds: int = 900,
    ):
        self.redis = redis
        self.attempts = attempts
        self.window_seconds = window_seconds
        self.account_attempts = account_attempts
        self.account_window_seconds = account_window_seconds
        self.account_backoff_seconds = account_backoff_seconds
        self.account_max_backoff_seconds = account_max_backoff_seconds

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

    async def transition_account(self, account: str, event: str = "check") -> int:
        digest = sha256(account.encode("utf-8")).hexdigest()
        prefix = f"auth:login:account:{{{digest}}}"
        try:
            return int(await self.redis.eval(
                _ACCOUNT_SCRIPT,
                2,
                f"{prefix}:failures",
                f"{prefix}:blocked",
                event,
                self.account_attempts,
                self.account_window_seconds,
                self.account_backoff_seconds,
                self.account_max_backoff_seconds,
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
