import asyncio

from alembic import context
from sqlalchemy.ext.asyncio import create_async_engine

from app.infrastructure.settings import get_settings
from app.infrastructure.models import Base


def run_migrations(connection):
    context.configure(connection=connection, target_metadata=Base.metadata)
    with context.begin_transaction():
        context.run_migrations()


async def online():
    settings = get_settings()
    if not settings.database_url:
        raise RuntimeError("Configure CREDLY_DATABASE_URL")
    engine = create_async_engine(settings.database_url.get_secret_value(), hide_parameters=True)
    async with engine.connect() as connection:
        await connection.run_sync(run_migrations)
    await engine.dispose()


if context.is_offline_mode():
    context.configure(url="postgresql+asyncpg://", target_metadata=Base.metadata,
                      literal_binds=True, dialect_opts={"paramstyle": "named"})
    with context.begin_transaction():
        context.run_migrations()
else:
    asyncio.run(online())
