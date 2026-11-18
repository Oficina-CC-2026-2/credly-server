import asyncio
from contextlib import asynccontextmanager
from uuid import uuid4
import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.postgres.models import Base, Tenant, User, UserRole

@asynccontextmanager
async def db_session():
    engine = create_async_engine("sqlite+aiosqlite://", hide_parameters=True)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
        await connection.execute(select(1))
        await connection.exec_driver_sql("PRAGMA foreign_keys=ON")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with sessions() as session:
        yield session
    await engine.dispose()

def test_email_unique_across_tenants():
    async def scenario():
        async with db_session() as session:
            t1 = Tenant(name="Tenant1", cnpj="11111111111111")
            t2 = Tenant(name="Tenant2", cnpj="22222222222222")
            session.add_all([t1, t2])
            await session.commit()
            
            u1 = User(tenant_id=t1.id, name="User1", email="test@example.com", hashed_password="hash", role=UserRole.colaborador)
            u2 = User(tenant_id=t2.id, name="User2", email="test@example.com", hashed_password="hash", role=UserRole.colaborador)
            session.add_all([u1, u2])
            await session.commit()
            
            u3 = User(tenant_id=t1.id, name="User3", email="test@example.com", hashed_password="hash", role=UserRole.colaborador)
            session.add(u3)
            with pytest.raises(IntegrityError):
                await session.commit()
    asyncio.run(scenario())


def test_email_is_normalized_and_case_insensitive_within_tenant():
    async def scenario():
        async with db_session() as session:
            tenant = Tenant(name="Tenant", cnpj="33333333333333")
            session.add(tenant)
            await session.flush()

            first = User(
                tenant_id=tenant.id, name="First", email="  Admin@Empresa.COM  ",
                hashed_password="hash", role=UserRole.admin,
            )
            session.add(first)
            await session.commit()
            assert first.email == "admin@empresa.com"

            duplicate = User(
                tenant_id=tenant.id, name="Duplicate", email="admin@empresa.com",
                hashed_password="hash", role=UserRole.admin,
            )
            session.add(duplicate)
            with pytest.raises(IntegrityError):
                await session.commit()

    asyncio.run(scenario())

def test_non_super_admin_requires_tenant_id():
    async def scenario():
        async with db_session() as session:
            u = User(name="User1", email="test@example.com", hashed_password="hash", role=UserRole.colaborador)
            session.add(u)
            with pytest.raises(IntegrityError):
                await session.commit()
    asyncio.run(scenario())

def test_manager_id_reference():
    async def scenario():
        async with db_session() as session:
            t = Tenant(name="Tenant", cnpj="123")
            session.add(t)
            await session.commit()
            
            m = User(tenant_id=t.id, name="Manager", email="m@ex.com", hashed_password="hash", role=UserRole.admin)
            session.add(m)
            await session.commit()
            
            u = User(tenant_id=t.id, name="User", email="u@ex.com", hashed_password="hash", role=UserRole.colaborador, manager_id=m.id)
            session.add(u)
            await session.commit()
            
            result = await session.scalar(select(User).where(User.email == "u@ex.com"))
            assert result.manager_id == m.id
    asyncio.run(scenario())

def test_alembic_upgrade_downgrade():
    import subprocess
    import os
    env = os.environ.copy()
    res_up = subprocess.run(["alembic", "upgrade", "head"], capture_output=True, text=True, cwd=".", env=env)
    
    if "Connection refused" in res_up.stderr or "OperationalError" in res_up.stderr:
        pytest.skip("PostgreSQL not running, skipping alembic test")
    
    assert res_up.returncode == 0, f"Upgrade failed: {res_up.stderr}"
    
    from alembic.config import Config
    from alembic.script import ScriptDirectory
    scripts = ScriptDirectory.from_config(Config("alembic.ini"))
    head_revision = scripts.get_revision(scripts.get_current_head())
    previous = head_revision.down_revision
    # Um merge de branches exige escolher uma revisão anterior explicitamente.
    target = previous[0] if isinstance(previous, tuple) else previous
    res_down = subprocess.run(["alembic", "downgrade", target or "base"], capture_output=True, text=True, cwd=".", env=env)
    assert res_down.returncode == 0, f"Downgrade failed: {res_down.stderr}"
    
    res_up2 = subprocess.run(["alembic", "upgrade", "head"], capture_output=True, text=True, cwd=".", env=env)
    assert res_up2.returncode == 0, f"Second upgrade failed: {res_up2.stderr}"
