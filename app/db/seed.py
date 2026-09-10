import asyncio
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.infrastructure.models import Tenant, User, UserRole
from app.core.security import hash_password
from app.infrastructure.settings import get_settings


async def seed():
    settings = get_settings()
    engine = create_async_engine(settings.database_url.get_secret_value())
    
    async with AsyncSession(engine) as session:
        # Create Super Admin
        super_admin = User(
            name="Super Admin",
            email="admin@credly.com",
            password_hash=hash_password("123456"),
            role=UserRole.super_admin,
        )
        session.add(super_admin)

        # Create Tenant A
        tenant_a = Tenant(
            name="Empresa A",
            cnpj="11111111111111",
        )
        session.add(tenant_a)

        # Create Tenant B
        tenant_b = Tenant(
            name="Empresa B",
            cnpj="22222222222222",
        )
        session.add(tenant_b)

        await session.flush()

        # Users for Empresa A
        admin_a = User(
            tenant_id=tenant_a.id,
            name="Admin A",
            email="admin@empresaa.com",
            password_hash=hash_password("123456"),
            role=UserRole.admin,
        )
        fin_a = User(
            tenant_id=tenant_a.id,
            name="Financeiro A",
            email="financeiro@empresaa.com",
            password_hash=hash_password("123456"),
            role=UserRole.financeiro,
        )
        colab_a = User(
            tenant_id=tenant_a.id,
            name="Colaborador A",
            email="colaborador@empresaa.com",
            password_hash=hash_password("123456"),
            role=UserRole.colaborador,
        )
        session.add_all([admin_a, fin_a, colab_a])

        # Users for Empresa B
        admin_b = User(
            tenant_id=tenant_b.id,
            name="Admin B",
            email="admin@empresab.com",
            password_hash=hash_password("123456"),
            role=UserRole.admin,
        )
        fin_b = User(
            tenant_id=tenant_b.id,
            name="Financeiro B",
            email="financeiro@empresab.com",
            password_hash=hash_password("123456"),
            role=UserRole.financeiro,
        )
        colab_b = User(
            tenant_id=tenant_b.id,
            name="Colaborador B",
            email="colaborador@empresab.com",
            password_hash=hash_password("123456"),
            role=UserRole.colaborador,
        )
        session.add_all([admin_b, fin_b, colab_b])

        await session.commit()
    
    await engine.dispose()
    print("Database seeded successfully.")


if __name__ == "__main__":
    asyncio.run(seed())
