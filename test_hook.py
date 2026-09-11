import asyncio
from sqlalchemy import text
from app.db.session import async_session_factory, engine

async def main():
    async with async_session_factory() as session:
        result = await session.execute(text("SELECT current_user, current_setting('role')"))
        print("ROWS:", result.fetchall())

    await engine.dispose()

if __name__ == "__main__":
    asyncio.run(main())
