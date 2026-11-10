import asyncio
from datetime import date
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.postgres.models import (
    Base,
    ExpenseCategory,
    PolicyRule,
    PolicyRuleType,
    ReimbursementPolicy,
    Tenant,
)
from app.domain.auth import AuthenticatedUser
from app.domain.cnpj import is_valid_cnpj, normalize_cnpj
from app.modules.policies.default_policy import STANDARD_CATEGORIES
from app.presentation.http.sprint3 import (
    CategoryPatch,
    CategoryWrite,
    TenantCreate,
    create_cat,
    create_tenant,
    delete_cat,
    list_cat,
    patch_cat,
)


SUPER_ADMIN = AuthenticatedUser(id=uuid4(), tenant_id=None, role="super_admin")


def test_cnpj_validator_checks_digits_and_normalizes_formatting():
    assert normalize_cnpj("11.222.333/0001-81") == "11222333000181"
    assert is_valid_cnpj("11.222.333/0001-81")
    assert not is_valid_cnpj("11.222.333/0001-82")
    assert not is_valid_cnpj("00.000.000/0000-00")
    assert not is_valid_cnpj("123")


def test_only_super_admin_creates_pending_tenant_with_default_categories():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async with sessions() as database:
            response = await create_tenant(
                TenantCreate(
                    name="Empresa Nova",
                    cnpj="11.222.333/0001-81",
                    plan="free",
                ),
                SUPER_ADMIN,
                database,
            )
        assert response.status == "pending"
        assert response.cnpj == "11222333000181"
        tenant_id = response.id
        async with sessions() as database:
            names = set(
                await database.scalars(
                    select(ExpenseCategory.name).where(
                        ExpenseCategory.tenant_id == tenant_id
                    )
                )
            )
            tenant = await database.get(Tenant, tenant_id)
            policy = await database.scalar(
                select(ReimbursementPolicy).where(
                    ReimbursementPolicy.tenant_id == tenant_id,
                    ReimbursementPolicy.ativa.is_(True),
                )
            )
        assert names == set(STANDARD_CATEGORIES)
        assert tenant is not None and tenant.updated_at is not None
        assert policy is not None
        assert policy.nome == "Política Padrão - Empresa Nova"
        assert policy.versao == 1

        admin = AuthenticatedUser(id=uuid4(), tenant_id=tenant_id, role="admin")
        async with sessions() as database:
            with pytest.raises(HTTPException) as exc:
                await create_tenant(
                    TenantCreate(name="Outra", cnpj="45.723.174/0001-10"),
                    admin,
                    database,
                )
        assert exc.value.status_code == 403
        await engine.dispose()

    asyncio.run(scenario())


def test_duplicate_cnpj_and_invalid_cnpj_are_rejected():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async with sessions() as database:
            first = await create_tenant(
                TenantCreate(name="Primeira", cnpj="11222333000181"),
                SUPER_ADMIN,
                database,
            )
        assert first.name == "Primeira"
        async with sessions() as database:
            with pytest.raises(HTTPException) as exc:
                await create_tenant(
                    TenantCreate(name="Segunda", cnpj="11.222.333/0001-81"),
                    SUPER_ADMIN,
                    database,
                )
        assert exc.value.status_code == 409
        with pytest.raises(ValueError):
            TenantCreate(name="Inválida", cnpj="11222333000182")
        await engine.dispose()

    asyncio.run(scenario())


def test_admin_manages_only_own_categories_and_cannot_delete_used_category():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        tenant_a, tenant_b = uuid4(), uuid4()
        async with sessions() as database:
            category_b = ExpenseCategory(tenant_id=tenant_b, name="Sigilosa")
            database.add_all(
                [
                    Tenant(id=tenant_a, name="A", cnpj="11222333000181"),
                    Tenant(id=tenant_b, name="B", cnpj="45723174000110"),
                ]
            )
            database.add(category_b)
            await database.commit()

        admin = AuthenticatedUser(id=uuid4(), tenant_id=tenant_a, role="admin")
        async with sessions() as database:
            created = await create_cat(CategoryWrite(name="Pedágio"), admin, database)
            category_id = created.id
            renamed = await patch_cat(
                category_id,
                CategoryPatch(name="Pedágios", active=False),
                admin,
                database,
            )
            listed = await list_cat(admin, database)
        assert renamed.name == "Pedágios"
        assert renamed.active is False
        assert [item.name for item in listed] == ["Pedágios"]

        async with sessions() as database:
            policy = ReimbursementPolicy(
                tenant_id=tenant_a,
                nome="Política",
                versao=1,
                vigente_desde=date(2026, 10, 5),
                ativa=True,
            )
            database.add(policy)
            await database.flush()
            database.add(
                PolicyRule(
                    policy_id=policy.id,
                    category_id=category_id,
                    tipo=PolicyRuleType.limite_por_despesa,
                    valor="100.00",
                    unidade="BRL",
                )
            )
            await database.commit()

        async with sessions() as database:
            with pytest.raises(HTTPException) as used:
                await delete_cat(category_id, admin, database)
            with pytest.raises(HTTPException) as other_tenant:
                await patch_cat(
                    category_b.id,
                    CategoryPatch(name="Não acessível"),
                    admin,
                    database,
                )
        assert used.value.status_code == 409
        assert other_tenant.value.status_code == 404
        await engine.dispose()

    asyncio.run(scenario())
