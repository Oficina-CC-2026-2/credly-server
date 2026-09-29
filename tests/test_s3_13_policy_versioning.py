import asyncio
from datetime import date
from decimal import Decimal
from uuid import uuid4

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.db.policy_repository import PolicyRepository
from app.db.postgres.models import (
    Base,
    PolicyRule,
    PolicyRuleType,
    ReimbursementPolicy,
    Tenant,
)
from app.modules.policies.service import PolicyVersionService


def test_editing_active_policy_creates_version_and_date_lookup_preserves_history():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async with sessions() as session:
            tenant = Tenant(name="Empresa", cnpj="90000000000000")
            session.add(tenant)
            await session.flush()
            original = ReimbursementPolicy(
                tenant_id=tenant.id,
                nome="Política",
                versao=1,
                vigente_desde=date(2026, 1, 1),
                ativa=True,
            )
            session.add(original)
            await session.flush()
            original_id = original.id
            session.add(PolicyRule(
                policy_id=original.id,
                category_id=uuid4(),
                tipo=PolicyRuleType.limite_por_despesa,
                valor=Decimal("80.00"),
                unidade="BRL",
            ))
            await session.commit()

            service = PolicyVersionService(PolicyRepository(session))
            created = await service.edit_active_policy(
                original_id,
                tenant.id,
                {"nome": "Política revisada", "vigente_desde": date(2026, 6, 1)},
            )
            assert created.id != original_id
            assert created.versao == 2
            assert created.ativa is True
            assert created.vigente_desde == date(2026, 6, 1)

            old = await session.get(ReimbursementPolicy, original_id)
            assert old.nome == "Política"
            assert old.ativa is False

            old_date = await service.policy_for_expense_date(
                tenant.id, date(2026, 5, 31)
            )
            new_date = await service.policy_for_expense_date(
                tenant.id, date(2026, 6, 1)
            )
            assert old_date.id == original_id
            assert old_date.rules[0].valor == Decimal("80.00")
            assert new_date.id == created.id
            assert new_date.rules[0].valor == Decimal("80.00")

            with pytest.raises(HTTPException) as exc:
                await service.edit_active_policy(
                    original_id, tenant.id, {"nome": "Tentativa retroativa"}
                )
            assert exc.value.status_code == 409

        await engine.dispose()

    asyncio.run(scenario())


def test_editing_active_rule_versions_policy_and_keeps_old_rule():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)

        async with sessions() as session:
            tenant = Tenant(name="Empresa", cnpj="80000000000000")
            session.add(tenant)
            await session.flush()
            policy = ReimbursementPolicy(
                tenant_id=tenant.id,
                nome="Política",
                versao=1,
                vigente_desde=date(2026, 1, 1),
                ativa=True,
            )
            session.add(policy)
            await session.flush()
            old_policy_id = policy.id
            rule = PolicyRule(
                policy_id=policy.id,
                category_id=uuid4(),
                tipo=PolicyRuleType.limite_por_despesa,
                valor=Decimal("80.00"),
                unidade="BRL",
            )
            session.add(rule)
            await session.commit()
            old_rule_id = rule.id

            repository = PolicyRepository(session)
            updated = await repository.update_rule(
                old_policy_id,
                old_rule_id,
                tenant.id,
                {"valor": Decimal("100.00")},
            )
            assert updated.policy_id != old_policy_id
            assert updated.valor == Decimal("100.00")
            old_rule = await session.get(PolicyRule, old_rule_id)
            assert old_rule.valor == Decimal("80.00")
            policies = list((await session.scalars(
                select(ReimbursementPolicy).order_by(ReimbursementPolicy.versao)
            )).all())
            assert [item.versao for item in policies] == [1, 2]
            assert [item.ativa for item in policies] == [False, True]

        await engine.dispose()

    asyncio.run(scenario())


def test_evaluation_uses_policy_effective_on_expense_date():
    from types import SimpleNamespace
    from app.modules.policies.engine import ExpenseInput, EvaluationStatus

    category = uuid4()
    tenant = uuid4()
    old = SimpleNamespace(rules=[SimpleNamespace(
        category_id=category,
        tipo=PolicyRuleType.limite_por_despesa,
        valor=Decimal("80.00"),
    )])
    new = SimpleNamespace(rules=[SimpleNamespace(
        category_id=category,
        tipo=PolicyRuleType.limite_por_despesa,
        valor=Decimal("120.00"),
    )])

    class EffectiveRepository:
        async def get_effective_policy(self, tenant_id, expense_date):
            assert tenant_id == tenant
            return old if expense_date < date(2026, 6, 1) else new

    async def scenario():
        service = PolicyVersionService(EffectiveRepository())
        old_result = await service.evaluate_expense(
            tenant,
            ExpenseInput(category, "Alimentação", Decimal("100.00"), date(2026, 5, 31), True),
            [],
        )
        new_result = await service.evaluate_expense(
            tenant,
            ExpenseInput(category, "Alimentação", Decimal("100.00"), date(2026, 6, 1), True),
            [],
        )
        assert old_result.status == EvaluationStatus.alerta
        assert new_result.status == EvaluationStatus.conforme

    asyncio.run(scenario())


def test_effective_lookup_ignores_inactive_draft_without_successor():
    async def scenario():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as connection:
            await connection.run_sync(Base.metadata.create_all)
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        async with sessions() as session:
            tenant = Tenant(name="Empresa", cnpj="70000000000000")
            session.add(tenant)
            await session.flush()
            active = ReimbursementPolicy(
                tenant_id=tenant.id,
                nome="Vigente",
                versao=1,
                vigente_desde=date(2026, 1, 1),
                ativa=True,
            )
            draft = ReimbursementPolicy(
                tenant_id=tenant.id,
                nome="Rascunho",
                versao=2,
                vigente_desde=date(2026, 2, 1),
                ativa=False,
            )
            session.add_all([active, draft])
            await session.commit()
            selected = await PolicyRepository(session).get_effective_policy(
                tenant.id, date(2026, 3, 1)
            )
            assert selected.id == active.id
        await engine.dispose()

    asyncio.run(scenario())
