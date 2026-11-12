import asyncio
from datetime import date
from decimal import Decimal
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.infrastructure.models import (
    PolicyRule,
    PolicyRuleType,
    ReimbursementPolicy,
    Tenant,
    Trip,
    TripStatus,
    User,
    UserRole,
)
from app.modules.policies.default_policy import seed_default_policy
from app.core.security import hash_password
from app.infrastructure.settings import get_settings


async def upsert_tenant(
    session: AsyncSession, *, tenant_id: UUID, name: str, cnpj: str
) -> Tenant:
    tenant = await session.scalar(select(Tenant).where(Tenant.cnpj == cnpj))
    if tenant is None:
        tenant = Tenant(id=tenant_id, name=name, cnpj=cnpj)
        session.add(tenant)
    else:
        tenant.name = name
    await session.flush()
    return tenant


async def upsert_user(
    session: AsyncSession,
    *,
    user_id: UUID,
    tenant_id: UUID | None,
    name: str,
    email: str,
    role: UserRole,
) -> User:
    query = select(User).where(
        User.tenant_id.is_(None) if tenant_id is None else User.tenant_id == tenant_id,
        func.lower(func.trim(User.email)) == email,
    )
    user = await session.scalar(query)
    if user is None:
        user = User(id=user_id, tenant_id=tenant_id, name=name, email=email)
        session.add(user)
    user.name = name
    user.email = email
    user.hashed_password = hash_password(get_settings().seed_password.get_secret_value())
    user.role = role
    user.is_active = True
    await session.flush()
    return user


async def upsert_policy_seed(
    session: AsyncSession, tenant_id: UUID, tenant_name: str | None = None
) -> ReimbursementPolicy:
    return await seed_default_policy(session, tenant_id, tenant_name=tenant_name)


async def upsert_trip(
    session: AsyncSession,
    *,
    trip_id: UUID,
    tenant_id: UUID,
    user_id: UUID,
    origin_city: str,
    start_date: date,
    end_date: date | None,
    status: TripStatus,
) -> Trip:
    trip = await session.get(Trip, trip_id)
    if trip is None:
        trip = Trip(id=trip_id, tenant_id=tenant_id, user_id=user_id)
        session.add(trip)
    trip.tenant_id = tenant_id
    trip.user_id = user_id
    trip.origin_city = origin_city
    trip.start_date = start_date
    trip.end_date = end_date
    trip.status = status
    await session.flush()
    return trip


async def seed():
    settings = get_settings()
    password = settings.seed_password.get_secret_value()
    if settings.environment == "production" and (password == "123456" or len(password) < 12):
        raise SystemExit("Configure CREDLY_SEED_PASSWORD com 12+ caracteres para semear em produção.")
    engine = create_async_engine(settings.async_database_url, hide_parameters=True)
    
    async with AsyncSession(engine) as session:
        await upsert_user(
            session,
            user_id=UUID("00000000-0000-0000-0000-000000000001"),
            tenant_id=None,
            name="Super Admin",
            email="admin@credly.com",
            role=UserRole.super_admin,
        )

        tenant_a = await upsert_tenant(
            session,
            tenant_id=UUID("bc715849-43e7-4ffd-9a02-f1d886be6567"),
            name="Empresa A",
            cnpj="11111111111111",
        )

        tenant_b = await upsert_tenant(
            session,
            tenant_id=UUID("74377a81-dd68-4f36-b2ef-09bbe9db260a"),
            name="Empresa B",
            cnpj="22222222222222",
        )

        users = (
            (UUID("00000000-0000-0000-0000-000000000101"), tenant_a.id,
             "Admin A", "admin@empresaa.com", UserRole.admin),
            (UUID("00000000-0000-0000-0000-000000000102"), tenant_a.id,
             "Financeiro A", "financeiro@empresaa.com", UserRole.financeiro),
            (UUID("00000000-0000-0000-0000-000000000103"), tenant_a.id,
             "Colaborador A", "colaborador@empresaa.com", UserRole.colaborador),
            (UUID("00000000-0000-0000-0000-000000000201"), tenant_b.id,
             "Admin B", "admin@empresab.com", UserRole.admin),
            (UUID("00000000-0000-0000-0000-000000000202"), tenant_b.id,
             "Financeiro B", "financeiro@empresab.com", UserRole.financeiro),
            (UUID("00000000-0000-0000-0000-000000000203"), tenant_b.id,
             "Colaborador B", "colaborador@empresab.com", UserRole.colaborador),
        )
        seeded_users = {}
        for user_id, tenant_id, name, email, role in users:
            seeded_users[email] = await upsert_user(
                session,
                user_id=user_id,
                tenant_id=tenant_id,
                name=name,
                email=email,
                role=role,
            )

        await upsert_policy_seed(session, tenant_a.id, tenant_a.name)
        await upsert_policy_seed(session, tenant_b.id, tenant_b.name)

        await upsert_trip(
            session,
            trip_id=UUID("40000000-0000-0000-0000-000000000001"),
            tenant_id=tenant_a.id,
            user_id=seeded_users["colaborador@empresaa.com"].id,
            origin_city="São Paulo",
            start_date=date(2026, 10, 10),
            end_date=None,
            status=TripStatus.aberta,
        )
        await upsert_trip(
            session,
            trip_id=UUID("40000000-0000-0000-0000-000000000002"),
            tenant_id=tenant_b.id,
            user_id=seeded_users["colaborador@empresab.com"].id,
            origin_city="Belo Horizonte",
            start_date=date(2026, 9, 15),
            end_date=date(2026, 9, 18),
            status=TripStatus.encerrada,
        )
        await session.commit()
    
    await engine.dispose()
    print("Database seeded successfully (safe to run again).")


if __name__ == "__main__":
    asyncio.run(seed())
