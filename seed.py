import asyncio
import uuid
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker
from app.db.postgres.models import Tenant, User, UserRole, Base

from app.infrastructure.settings import get_settings

settings = get_settings()
DATABASE_URL = settings.async_database_url

async def seed():
    engine = create_async_engine(DATABASE_URL, echo=True)
    async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    # Nota: Em um ambiente real, você não deve rodar create_all no seed. 
    # Use as migrations do Alembic. 
    # Aqui vamos assumir que as tabelas já foram criadas pelas migrations.

    async with async_session() as session:
        # 1. Criação do Super Admin (Sem Tenant)
        super_admin = User(
            name="Super Admin Geral",
            email="superadmin@credly.com",
            hashed_password="hashed_password_super_admin", # Use um hash real na prática
            role=UserRole.super_admin,
        )
        session.add(super_admin)

        # 2. Criação dos Tenants
        tenant_a = Tenant(
            name="Empresa A",
            cnpj="11111111111111",
            plan="premium"
        )
        tenant_b = Tenant(
            name="Empresa B",
            cnpj="22222222222222",
            plan="free"
        )
        session.add_all([tenant_a, tenant_b])
        await session.commit() # Commit para obter os IDs gerados

        # 3. Criação de usuários para a Empresa A
        admin_a = User(
            tenant_id=tenant_a.id,
            name="Admin Empresa A",
            email="admin@empresaa.com",
            hashed_password="hashed_password",
            role=UserRole.admin,
        )
        session.add(admin_a)
        await session.commit() # Precisamos do ID do admin para usar como manager

        financeiro_a = User(
            tenant_id=tenant_a.id,
            name="Financeiro Empresa A",
            email="financeiro@empresaa.com",
            hashed_password="hashed_password",
            role=UserRole.financeiro,
            manager_id=admin_a.id  # O financeiro também pode ter o admin como gestor se desejar
        )
        
        colaborador_a = User(
            tenant_id=tenant_a.id,
            name="Colaborador Empresa A",
            email="colaborador@empresaa.com",
            hashed_password="hashed_password",
            role=UserRole.colaborador,
            manager_id=admin_a.id  # Colaborador tendo o admin como gestor
        )
        session.add_all([financeiro_a, colaborador_a])

        # 4. Criação de usuários para a Empresa B
        admin_b = User(
            tenant_id=tenant_b.id,
            name="Admin Empresa B",
            email="admin@empresab.com",
            hashed_password="hashed_password",
            role=UserRole.admin,
        )
        session.add(admin_b)
        await session.commit() 

        financeiro_b = User(
            tenant_id=tenant_b.id,
            name="Financeiro Empresa B",
            email="financeiro@empresab.com",
            hashed_password="hashed_password",
            role=UserRole.financeiro,
            manager_id=admin_b.id
        )
        
        colaborador_b = User(
            tenant_id=tenant_b.id,
            name="Colaborador Empresa B",
            email="colaborador@empresab.com",
            hashed_password="hashed_password",
            role=UserRole.colaborador,
            manager_id=admin_b.id
        )
        session.add_all([financeiro_b, colaborador_b])

        await session.commit()
        print("✅ Seed finalizado com sucesso!")

if __name__ == "__main__":
    asyncio.run(seed())
