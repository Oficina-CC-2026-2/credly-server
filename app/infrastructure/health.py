"""Readiness checks for the services the API depends on."""
import asyncio
from urllib.request import urlopen

from redis.asyncio import Redis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.infrastructure.settings import Settings

CHECK_TIMEOUT_SECONDS = 3


class DependencyHealth:
    """Ping Postgres, MongoDB, Redis and object storage without exposing errors."""

    def __init__(self, settings: Settings, sessions: async_sessionmaker | None, redis: Redis):
        from motor.motor_asyncio import AsyncIOMotorClient

        self.sessions = sessions
        self.redis = redis
        self.mongo = AsyncIOMotorClient(settings.mongo_url.get_secret_value(),
                                        serverSelectionTimeoutMS=2000)
        self.storage_url = (settings.object_storage_health_url
                            or settings.object_storage_endpoint.rstrip("/") + "/minio/health/live")

    async def check(self) -> dict[str, bool]:
        names = ("postgres", "mongodb", "redis", "object_storage")
        results = await asyncio.gather(
            *(asyncio.wait_for(probe, CHECK_TIMEOUT_SECONDS) for probe in (
                self._postgres(), self._mongo(), self.redis.ping(), self._storage())),
            return_exceptions=True,
        )
        return {name: not isinstance(result, BaseException) for name, result in zip(names, results)}

    def close(self) -> None:
        self.mongo.close()

    async def _postgres(self) -> None:
        if self.sessions is None:
            raise RuntimeError("database not configured")
        async with self.sessions() as session:
            await session.execute(text("SELECT 1"))

    async def _mongo(self) -> None:
        await self.mongo.admin.command("ping")

    async def _storage(self) -> None:
        def probe() -> None:
            with urlopen(self.storage_url, timeout=CHECK_TIMEOUT_SECONDS) as response:
                if response.status != 200:
                    raise RuntimeError("object storage not ready")

        await asyncio.to_thread(probe)
