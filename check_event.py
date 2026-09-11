import asyncio
from app.db.session import async_session_factory
from sqlalchemy import text

async def main():
    async with async_session_factory() as session:
        result = await session.execute(text("SELECT current_user, current_setting('role');"))
        print(result.fetchall())

if __name__ == "__main__":
    asyncio.run(main())
